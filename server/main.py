import asyncio
import os
import re
import secrets
import smtplib
import string
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import httpx
import yaml
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.requests import Request
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")  # 抑制低光QR误检刷屏
import cv2  # noqa: E402
import numpy as np  # noqa: E402

import batch
import colors
import db
import emailer
import volume
from auth import (Auth, check_pi_secret, hash_password, make_jwt,
                  public_user, sign_unlock, validate_password, verify_password)
from wechat import WeChat

BASE = Path(__file__).resolve().parent
CFG = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))

# 云托管部署：敏感配置用环境变量注入，覆盖 config.yaml
for _sec, _key, _env in [("security", "jwt_secret", "JWT_SECRET"),
                         ("security", "pi_secret", "PI_SECRET"),
                         ("wechat", "appid", "WX_APPID"),
                         ("wechat", "secret", "WX_SECRET"),
                         ("wechat", "remind_template_id", "WX_TEMPLATE_ID")]:
    if os.environ.get(_env):
        CFG[_sec][_key] = os.environ[_env]
if os.environ.get("PRINT_PI_LOCAL") is not None:
    CFG["print"]["pi_local_api"] = os.environ["PRINT_PI_LOCAL"]
PUBLIC_SITE_URL = os.environ.get("PUBLIC_SITE_URL", "").rstrip("/")
ALLOW_DB_TRANSFER = bool(os.environ.get("ALLOW_DB_TRANSFER"))

auth = Auth(CFG["security"]["jwt_secret"])
wx = WeChat(CFG["wechat"]["appid"], CFG["wechat"]["secret"],
            CFG["wechat"].get("remind_template_id", ""))
PI_SECRET = CFG["security"]["pi_secret"]
WARN_DAYS = CFG["rules"]["warn_days"]
UNLOCK_TTL = CFG["rules"]["unlock_valid_seconds"]
ADMIN_BOOTSTRAP_OPENIDS = set(CFG["bootstrap"].get("admin_openids") or [])
MANAGER_BOOTSTRAP_OPENIDS = set(CFG["bootstrap"].get("manager_openids") or [])
DEV_LOGIN = bool(CFG["wechat"].get("dev_login"))   # 仅内网调试：code 带 "dev:" 前缀时跳过微信验证
STOCK_KEEP_DAYS = CFG["rules"].get("stocktake_keep_days", 7)
NODE_ONLINE_SECONDS = 60   # 心跳 10s 一次，超过 60s 没心跳判离线
PI_LOCAL = (CFG["print"].get("pi_local_api") or "").rstrip("/")
DEFAULT_CAPACITY_ML = int(CFG.get("fridge", {}).get("capacity_ml") or 150000)
PHOTO_DIR = Path(CFG["paths"].get("photo_dir") or (db.DATA_DIR / "photos"))
PHOTO_DIR.mkdir(parents=True, exist_ok=True)
AWAIT_SCAN_BUFFER_SECONDS = 120   # 后端兜底比屏幕动态限时多留 2 分钟
QUEUE_EXPIRE_HOURS = 24     # 满柜排队多久未完成自动过期


def build_tag() -> str:
    """线上版本标识：BUILD_TAG 环境变量优先，其次 Git 短 sha，最后退回启动时间戳。"""
    tag = os.environ.get("BUILD_TAG")
    if tag:
        return tag
    try:
        import subprocess
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=BASE,
                             capture_output=True, text=True, timeout=3).stdout.strip()
        if sha:
            return "git-" + sha
    except Exception:
        pass
    return "boot-" + datetime.now().strftime("%Y%m%d-%H%M%S")


def _find_bootstrap_user(c, openid: str, username: str):
    """定位要开通网站账号的用户：优先 openid，其次按姓名找宿管/超管，
    再退化为「库里唯一的超管」（运维只填登录名与密码时的常见情形）。"""
    if openid:
        return c.execute("SELECT * FROM users WHERE openid=?", (openid,)).fetchone()
    row = c.execute("SELECT * FROM users WHERE name=? AND role IN ('admin','manager')",
                    (username,)).fetchone()
    if row:
        return row
    admins = c.execute("SELECT * FROM users WHERE role='admin' AND openid<>? ORDER BY id",
                       (UNCLAIMED_OPENID,)).fetchall()
    return admins[0] if len(admins) == 1 else None


def bootstrap_web_account():
    """网站账号体系首次上线：控制台设 WEB_BOOTSTRAP_USERNAME/PASSWORD(/OPENID) 后自动开通首个账号。
    仅在该用户尚无网站账号时创建，重复发版不会重置已设的密码。"""
    username = (os.environ.get("WEB_BOOTSTRAP_USERNAME") or "").strip()
    password = os.environ.get("WEB_BOOTSTRAP_PASSWORD") or ""
    openid = (os.environ.get("WEB_BOOTSTRAP_OPENID") or "").strip()
    if not username or not password:
        return
    if msg := validate_password(password):
        print(f"[bootstrap] 环境变量密码不符合规则：{msg}，跳过网站账号自举")
        return
    c = db.conn()
    row = _find_bootstrap_user(c, openid, username)
    if not row:
        if c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            # 全新部署空库：直接创建首个超管，网站独立运行不依赖小程序登录
            c.execute("INSERT INTO users(openid,name,role,web_username,password_hash,"
                      "must_change_password) VALUES(?,?,?,?,?,1)",
                      (openid or f"web-{username}", username, "admin", username,
                       hash_password(password)))
            db.log_event("web_account_bootstrap", "system", f"空库自举超管 {username}")
            print(f"[bootstrap] 空库已创建超管网站账号 {username}，首次登录须改密")
            return
        print("[bootstrap] 未找到对应用户（可用 WEB_BOOTSTRAP_OPENID 指定），跳过网站账号自举")
        return
    if row["web_username"]:
        print(f"[bootstrap] 用户已有网站账号 {row['web_username']}，跳过")
        return
    c.execute("UPDATE users SET web_username=?, password_hash=?, must_change_password=1 WHERE id=?",
              (username, hash_password(password), row["id"]))
    db.log_event("web_account_bootstrap", "system",
                 f"{row['name']} -> 网站账号 {username}")
    print(f"[bootstrap] 已开通网站账号 {username}（用户 {row['name']}），首次登录须改密")


def storage_days() -> int:
    try:
        return max(1, min(60, int(db.get_setting("storage_days", "6"))))
    except ValueError:
        return 6


def fridge_locked(fridge_id: str) -> bool:
    return db.get_setting(f"fridge_locked:{fridge_id}", "0") == "1"


def _managers_for_fridge(fridge_id: str) -> list[dict]:
    """该楼的宿管/超管；楼内没有则退回全部宿管/超管。"""
    rs = rows("SELECT u.* FROM users u JOIN buildings b ON b.name=u.building "
              "WHERE b.fridge_id=? AND u.role IN ('manager','admin')", (fridge_id,))
    return rs or rows("SELECT * FROM users WHERE role IN ('manager','admin')")


def _reminded(user_id: int, channel: str, detail_prefix: str) -> bool:
    # 只有真正送达才算已提醒：缺邮箱/未验证/发送失败的下次还会重试
    r = db.conn().execute(
        "SELECT id FROM reminders WHERE user_id=? AND channel=? AND status='sent' "
        "AND detail LIKE ? LIMIT 1",
        (user_id, channel, detail_prefix + "%")).fetchone()
    return bool(r)


def _log_reminder(item_id, user_id, channel: str, ok: bool, msg: str):
    db.conn().execute(
        "INSERT INTO reminders(item_id,user_id,channel,status,detail) VALUES(?,?,?,?,?)",
        (item_id, user_id, channel, "sent" if ok else "skipped", msg))


# ---------- 通知只走邮件 ----------
def _user_email(u: dict) -> tuple[str, str]:
    """取可发信邮箱；缺失或未验证返回空串和跳过原因。"""
    email = (u.get("email") or "").strip()
    if not email:
        return "", "未绑定邮箱"
    if not u.get("email_verified"):
        return "", "邮箱未验证"
    return email, ""


def _send_mail(to: str, subject: str, body: str) -> tuple[bool, str]:
    try:
        emailer.send_mail(to, subject, body)
    except Exception as e:
        return False, f"邮件发送失败: {e}"
    return True, f"邮件已发送 {to}"


async def _mail_user(u: dict, subject: str, body: str) -> tuple[bool, str]:
    to, why = _user_email(u)
    if not to:
        return False, f"{why}，跳过邮件"
    return await run_in_threadpool(_send_mail, to, subject, body)


def _body_take_by_noon(owner_name: str, item_name: str, expire_at: str) -> str:
    """未超期物品的取物提醒正文：到期日次日中午十二点前取出。"""
    deadline = (datetime.strptime(expire_at[:10], "%Y-%m-%d").date()
                + timedelta(days=1)).isoformat()
    return (f"{owner_name or '同学'}，你的物品「{item_name}」存放至 {expire_at}，"
            f"请于明日({deadline})中午十二点前到冰箱取出。\n"
            f"超期未取将由宿管清理并邮件通知你。")


async def run_batch_reminders() -> int:
    """批次提醒：存放至次日起算第 7 天提醒学生+宿管，第 8 天催宿管清理并升级。"""
    today = date.today()
    items = rows("SELECT i.*, u.openid AS owner_openid, u.email AS owner_email, "
                 "u.email_verified AS owner_email_verified, u.name AS owner_name "
                 "FROM items i JOIN users u ON u.id=i.user_id "
                 "WHERE i.status IN ('active','pending_claim')")
    sent = 0
    mgr_todo: dict[str, list[dict]] = {}
    for it in items:
        try:
            keep = date.fromisoformat((it.get("expire_at") or "")[:10])
        except ValueError:
            continue
        overdue = (today - keep).days
        if overdue < 1:
            continue
        tag = f"{it.get('batch_no') or '?'}|{it['expire_at']}|{it['code']}"
        if not _reminded(it["user_id"], "batch7", tag):
            owner = {"email": it.get("owner_email"),
                     "email_verified": it.get("owner_email_verified")}
            body = (f"{it.get('owner_name') or '同学'}，你的物品「{it['name']}」"
                    f"（编码 {it['code']}）存放至 {it['expire_at']}，已超期 {overdue} 天，"
                    f"请尽快到冰箱取出。\n超期未取将由宿管清理并另行通知。")
            ok, msg = await _mail_user(owner, f"寝室冰箱 - 「{it['name']}」已过存放期", body)
            _log_reminder(it["id"], it["user_id"], "batch7", ok, f"{tag} {msg}")
            sent += 1
        if overdue >= 2:
            mgr_todo.setdefault(it["fridge_id"], []).append(it)
            if not it.get("escalated"):
                db.conn().execute("UPDATE items SET escalated=1 WHERE id=?", (it["id"],))
    for fridge, its in mgr_todo.items():
        by_batch: dict[str, list[dict]] = {}
        for it in its:
            by_batch.setdefault(str(it.get("batch_no") or "?"), []).append(it)
        for bno, group in by_batch.items():
            cycle = min(g["expire_at"] for g in group)
            tag = f"batch{bno}|{cycle}|{fridge}"
            listing = "\n".join(
                f"- {g['name']}（编码 {g['code']}）存放至 {g['expire_at']}" for g in group)
            for m in _managers_for_fridge(fridge):
                if _reminded(m["id"], "batch8", tag):
                    continue
                body = (f"{m.get('name') or '宿管'}，以下 {len(group)} 件物品存放超期未取，"
                        f"请前往清理：\n{listing}\n"
                        f"清理后请在管理页对每个物品点「依规清理」，系统会邮件通知学生。")
                ok, msg = await _mail_user(
                    m, f"寝室冰箱 - 编号{bno} 待清理（{len(group)} 件）", body)
                _log_reminder(None, m["id"], "batch8", ok, f"{tag} {msg}")
                sent += 1
    if sent:
        db.log_event("batch_remind", "system", f"超期批次提醒 {sent} 条")
    return sent


async def run_preexpire_reminders() -> int:
    """默认存放 6 天：到期前 1 天（存放第 6 天）给主人发邮件，按物品+到期日去重。"""
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    items = rows("SELECT i.*, u.name AS owner_name, u.email AS owner_email, "
                 "u.email_verified AS owner_email_verified "
                 "FROM items i JOIN users u ON u.id=i.user_id "
                 "WHERE i.status IN ('active','pending_claim') AND i.expire_at=?", (tomorrow,))
    unclaimed_id = ensure_unclaimed_user()["id"]
    sent = 0
    for it in items:
        if it["user_id"] == unclaimed_id:
            continue
        tag = f"{it['expire_at']}|{it['code']}"
        if _reminded(it["user_id"], "preexpire", tag):
            continue
        owner = {"email": it.get("owner_email"), "email_verified": it.get("owner_email_verified")}
        body = _body_take_by_noon(it.get("owner_name"), it["name"], it["expire_at"])
        ok, msg = await _mail_user(owner, f"寝室冰箱 - 「{it['name']}」明天到期", body)
        _log_reminder(it["id"], it["user_id"], "preexpire", ok, f"{tag} {msg}")
        sent += 1
    if sent:
        db.log_event("preexpire_remind", "system", f"到期前1天提醒 {sent} 件")
    return sent


async def batch_remind_loop():
    while True:
        try:
            await run_preexpire_reminders()
            await run_batch_reminders()
        except Exception as e:
            print(f"[batch_remind] 失败: {e}")
        await asyncio.sleep(3600)


def await_scan_seconds(total_qty: int, class_count: int) -> int:
    """与触控屏一致：首件 60s，之后每件 +15s，每多一类 +60s，再加 2 分钟兜底。"""
    total = max(1, int(total_qty or 1))
    classes = max(1, int(class_count or 1))
    return (60 + (total - 1) * 15 + (classes - 1) * 60) + AWAIT_SCAN_BUFFER_SECONDS


def _await_created(row: dict) -> datetime | None:
    try:
        return datetime.strptime(str(row["created_at"])[:19], "%Y-%m-%d %H:%M:%S")
    except (KeyError, ValueError, TypeError):
        return None


async def awaiting_scan_loop():
    """未扫标签/未输码超过本批动态时限 -> 作废；门自始至终没开，物品没进箱。"""
    while True:
        try:
            now = datetime.now()
            voided = []
            for r in rows("SELECT id, quantity, group_id, created_at FROM items "
                          "WHERE status='awaiting_scan'"):
                created = _await_created(r)
                if not created:
                    continue
                gid = (r["group_id"] or "").strip()
                if gid:
                    group = rows("SELECT quantity FROM items WHERE group_id=? "
                                 "AND status='awaiting_scan'", (gid,))
                    total_qty = sum(int(g["quantity"] or 1) for g in group)
                    classes = len(group)
                else:
                    total_qty, classes = int(r["quantity"] or 1), 1
                if now - created > timedelta(seconds=await_scan_seconds(total_qty, classes)):
                    db.conn().execute("UPDATE items SET status='cancelled' WHERE id=?", (r["id"],))
                    voided.append(r["id"])
            if voided:
                db.log_event("awaiting_void", "system", f"{len(voided)} 条登记未扫码，已作废")
        except Exception as e:
            print(f"[awaiting] 失败: {e}")
        await asyncio.sleep(60)


async def queue_expire_loop():
    """满柜排队超过 24 小时未完成 -> 过期，避免宿管清单越积越多。"""
    while True:
        try:
            cutoff = (datetime.now() - timedelta(hours=QUEUE_EXPIRE_HOURS)
                      ).strftime("%Y-%m-%d %H:%M:%S")
            rs = rows("SELECT id FROM queue WHERE status IN ('waiting','notified') "
                      "AND created_at < ?", (cutoff,))
            for r in rs:
                db.conn().execute("UPDATE queue SET status='expired' WHERE id=?", (r["id"],))
            if rs:
                db.log_event("queue_expire", "system", f"{len(rs)} 人排队超时未到店")
        except Exception as e:
            print(f"[queue_expire] 失败: {e}")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    bootstrap_web_account()
    tasks = [asyncio.create_task(batch_remind_loop()),
             asyncio.create_task(awaiting_scan_loop()),
             asyncio.create_task(queue_expire_loop())]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="宿舍冰箱管理后端", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])

me_dep = auth.user
optional_user = auth.optional_user
manager_dep = auth.require_role("manager", "admin")   # 物品域：宿管+超管
admin_dep = auth.require_role("admin")                # 用户/日志/角色：仅超管


# ---------- 工具 ----------
def rows(sql, args=()):
    # 用户行的 password_hash 绝不回传前端；其余表原样
    return [public_user(dict(r)) if "password_hash" in r.keys()
            else dict(r) for r in db.conn().execute(sql, args).fetchall()]


def gen_code():
    return uuid.uuid4().hex[:8].upper()


# ---------- 楼宇（注册选楼 / 宿管筛选 / 超管维护） ----------
@app.get("/api/v1/buildings")
def list_buildings():
    """公开：登录绑定页要选楼（彼时尚无 token）；顺带返回超管联系方式供学生页展示。"""
    return {"buildings": rows("SELECT * FROM buildings ORDER BY name"),
            "admin_contact": db.get_setting("admin_contact")}


class BuildingReq(BaseModel):
    name: str
    fridge_id: str


@app.post("/api/v1/admin/buildings")
def add_building(req: BuildingReq, admin: dict = Depends(admin_dep)):
    name, fridge = req.name.strip(), req.fridge_id.strip()
    if not name or not fridge:
        raise HTTPException(400, "楼宇名和冰箱编号不能为空")
    if db.conn().execute("SELECT name FROM buildings WHERE name=?", (name,)).fetchone():
        raise HTTPException(400, "楼宇已存在")
    db.conn().execute("INSERT INTO buildings(name, fridge_id) VALUES(?, ?)", (name, fridge))
    db.log_event("building_add", admin["openid"], f"{name} -> {fridge}")
    return {"ok": True}


@app.delete("/api/v1/admin/buildings/{name}")
def delete_building(name: str, admin: dict = Depends(admin_dep)):
    if not db.conn().execute("SELECT name FROM buildings WHERE name=?", (name,)).fetchone():
        raise HTTPException(404, "楼宇不存在")
    n = db.conn().execute("SELECT COUNT(*) FROM buildings").fetchone()[0]
    if n <= 1:
        raise HTTPException(400, "至少保留一栋楼")
    used = db.conn().execute(
        "SELECT COUNT(*) FROM users WHERE building=?", (name,)).fetchone()[0]
    if used:
        raise HTTPException(400, f"还有 {used} 名学生属于该楼，请先迁移后再删除")
    db.conn().execute("DELETE FROM buildings WHERE name=?", (name,))
    db.log_event("building_del", admin["openid"], name)
    return {"ok": True}


class ContactReq(BaseModel):
    value: str


@app.post("/api/v1/admin/contact")
def set_admin_contact(req: ContactReq, admin: dict = Depends(admin_dep)):
    db.set_setting("admin_contact", req.value.strip())
    db.log_event("contact_set", admin["openid"], req.value.strip() or "(清空)")
    return {"ok": True}


# ---------- 登录 / 账号 ----------
class LoginReq(BaseModel):
    code: str
    name: str = ""
    room: str = ""
    phone: str = ""
    building: str = ""


@app.post("/api/v1/wx/login")
async def login(req: LoginReq):
    name, room = req.name.strip(), req.room.strip()
    building = req.building.strip()
    if DEV_LOGIN and req.code.startswith("dev:"):
        openid = "dev_" + req.code[4:]
    else:
        try:
            openid = await wx.code2session(req.code)
        except Exception as e:
            raise HTTPException(400, str(e))
    c = db.conn()
    row = c.execute("SELECT * FROM users WHERE openid=?", (openid,)).fetchone()
    if building and not c.execute("SELECT name FROM buildings WHERE name=?", (building,)).fetchone():
        raise HTTPException(400, "楼宇不存在，请重新选择")
    # 楼宇首次补选可由学生自己完成（历史账号）；改楼由宿管/超管操作（/users/{id}/building）
    bound = bool(row and row["name"] and row["room"] and row["building"])
    if not bound and not (name and room and building):
        raise HTTPException(400, "NEED_BIND:请填写姓名、房间号并选择楼宇")
    if row:
        if openid in ADMIN_BOOTSTRAP_OPENIDS:
            role = "admin"
        elif openid in MANAGER_BOOTSTRAP_OPENIDS and row["role"] == "student":
            role = "manager"
        else:
            role = row["role"]
        sets, args = [], []
        for field, val in [("name", name), ("room", room), ("phone", req.phone)]:
            if val:
                sets.append(f"{field}=?"); args.append(val)
        if building and not row["building"]:
            sets.append("building=?"); args.append(building)
        if role != row["role"]:
            sets.append("role=?"); args.append(role)
        if sets:
            args.append(openid)
            c.execute(f"UPDATE users SET {','.join(sets)} WHERE openid=?", args)
        user = public_user(dict(c.execute("SELECT * FROM users WHERE openid=?", (openid,)).fetchone()))
    else:
        role = "admin" if openid in ADMIN_BOOTSTRAP_OPENIDS else (
            "manager" if openid in MANAGER_BOOTSTRAP_OPENIDS else "student")
        cur = c.execute("INSERT INTO users(openid,name,room,phone,role,building) VALUES(?,?,?,?,?,?)",
                        (openid, name, room, req.phone, role, building))
        user = public_user(dict(c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()))
        db.log_event("register", openid, f"role={role} name={name} room={room} building={building}")
    token = make_jwt(openid, role, CFG["security"]["jwt_secret"],
                     CFG["security"]["jwt_expire_hours"])
    return {"token": token, "role": role, "user": user}


# ---------- 网站登录（账号+密码，内网自用；签同格式 JWT，openid 对应用户） ----------
class WebLoginReq(BaseModel):
    username: str
    password: str


@app.post("/api/v1/web/login")
def web_login(req: WebLoginReq):
    """网站账号密码登录：学生用学号（student_id），宿管/超管也可用自定义账号。
    显示名允许重名，命中多个同密码账号时要求改用学号登录。"""
    username, password = req.username.strip(), req.password
    if not username or not password:
        raise HTTPException(400, "账号和密码不能为空")
    c = db.conn()
    rows = c.execute("SELECT * FROM users WHERE student_id=? OR web_username=?",
                     (username, username)).fetchall()
    rows = [r for r in rows if r["openid"] != UNCLAIMED_OPENID]
    matched = [r for r in rows if verify_password(password, r["password_hash"] or "")]
    if len(matched) > 1:
        raise HTTPException(400, "存在重名账号，请改用学号登录")
    if not matched:
        raise HTTPException(401, "账号或密码错误")
    row = matched[0]
    token = make_jwt(row["openid"], row["role"], CFG["security"]["jwt_secret"],
                     CFG["security"]["jwt_expire_hours"])
    return {"token": token, "role": row["role"], "user": public_user(dict(row)),
            "must_change_password": bool(row["must_change_password"])}


class WebPasswordReq(BaseModel):
    old_password: str
    new_password: str


@app.post("/api/v1/web/change-password")
def web_change_password(req: WebPasswordReq, user: dict = Depends(me_dep)):
    """网站用户自助改密：须提供旧密码，新密码不少于 6 位。"""
    if msg := validate_password(req.new_password):
        raise HTTPException(400, msg)
    row = db.conn().execute("SELECT password_hash FROM users WHERE id=?",
                            (user["id"],)).fetchone()
    if not row or not verify_password(req.old_password, row["password_hash"] or ""):
        raise HTTPException(400, "原密码错误")
    db.conn().execute("UPDATE users SET password_hash=?, must_change_password=0 WHERE id=?",
                      (hash_password(req.new_password), user["id"]))
    db.log_event("web_password_change", user["openid"], "网站账号改密")
    return {"ok": True}


class WebAccountReq(BaseModel):
    web_username: str
    password: str
    must_change_password: bool = False
    openid: str = ""          # 仅 Pi 通道的 bootstrap 端点用：按 openid 找用户


class CreateUserReq(BaseModel):
    web_username: str
    password: str
    name: str
    room: str
    building: str
    role: str = "manager"
    quota: int = 5
    quota_per_class: int = 8
    email: str = ""
    student_id: str = ""
    phone: str = ""


@app.post("/api/v1/admin/users")
def create_user(req: CreateUserReq, admin: dict = Depends(admin_dep)):
    """超管新增独立网站账号，默认宿管，不依赖已有小程序用户。"""
    username = req.web_username.strip()
    name, room, building = req.name.strip(), req.room.strip(), req.building.strip()
    if not username or not name or not room or not building:
        raise HTTPException(400, "登录名、姓名、寝室和楼宇不能为空")
    if msg := validate_password(req.password):
        raise HTTPException(400, msg)
    if req.role not in ("student", "manager", "admin"):
        raise HTTPException(400, "非法角色")
    if not (1 <= req.quota <= 50):
        raise HTTPException(400, "类数额度需在 1~50 之间")
    if not (1 <= req.quota_per_class <= 50):
        raise HTTPException(400, "每类件数额度需在 1~50 之间")
    try:
        email = emailer.normalized_admin_email(req.email)
    except ValueError as e:
        raise HTTPException(400, str(e))
    c = db.conn()
    if not c.execute("SELECT name FROM buildings WHERE name=?", (building,)).fetchone():
        raise HTTPException(400, "楼宇不存在")
    if c.execute("SELECT id FROM users WHERE web_username=?", (username,)).fetchone():
        raise HTTPException(400, "网站账号已被占用")
    student_id = req.student_id.strip() or None
    if student_id and c.execute("SELECT id FROM users WHERE student_id=?", (student_id,)).fetchone():
        raise HTTPException(400, "学号已被其他账号占用")
    openid = f"web-{uuid.uuid4().hex}"
    cur = c.execute(
        "INSERT INTO users(openid,name,room,phone,role,building,web_username,password_hash,"
        "must_change_password,email,student_id,email_verified,quota,quota_per_class) "
        "VALUES(?,?,?,?,?,?,?,?,1,?,?,0,?,?)",
        (openid, name, room, req.phone.strip(), req.role, building, username,
         hash_password(req.password), email, student_id, req.quota, req.quota_per_class))
    user = public_user(dict(c.execute("SELECT * FROM users WHERE id=?",
                                      (cur.lastrowid,)).fetchone()))
    db.log_event("admin_user_create", admin["openid"],
                 f"user#{user['id']} {username} role={req.role} building={building}")
    return {"ok": True, "user": user}


@app.post("/api/v1/admin/users/{user_id}/web-account")
def set_web_account(user_id: int, req: WebAccountReq,
                    admin: dict = Depends(admin_dep)):
    """超管给任意用户开通/重置网站登录账号（与小程序 openid 一一对应）。"""
    username = req.web_username.strip()
    if not username or not req.password:
        raise HTTPException(400, "网站账号和密码不能为空")
    if msg := validate_password(req.password):
        raise HTTPException(400, msg)
    c = db.conn()
    row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    dup = c.execute("SELECT id FROM users WHERE web_username=? AND id<>?",
                    (username, user_id)).fetchone()
    if dup:
        raise HTTPException(400, "网站账号已被占用")
    c.execute("UPDATE users SET web_username=?, password_hash=?, must_change_password=? WHERE id=?",
              (username, hash_password(req.password), int(req.must_change_password), user_id))
    db.log_event("web_account_set", admin["openid"],
                 f"user#{user_id} {row['name']} -> 网站账号 {username}")
    return {"ok": True, "web_username": username}


@app.post("/api/v1/admin/web-account-init")
def web_account_init(req: WebAccountReq, x_pi_secret: Optional[str] = Header(None)):
    """开通/重置网站账号（Pi 密钥通道）：给指定 openid 或用户 id 设定网站登录名与初始密码。
    用于网站账号体系首次上线时由派上执行一条 curl 完成 bootstrap，之后走超管后台日常维护。
    密码只在这里作为入参，不写日志。"""
    check_pi_secret(x_pi_secret, PI_SECRET)
    if not req.web_username.strip() or not req.password:
        raise HTTPException(400, "网站账号和密码不能为空")
    if msg := validate_password(req.password):
        raise HTTPException(400, msg)
    c = db.conn()
    row = c.execute("SELECT * FROM users WHERE openid=?", (req.openid,)).fetchone() if req.openid else None
    if not row:
        raise HTTPException(404, "未找到该 openid 对应的用户")
    dup = c.execute("SELECT id FROM users WHERE web_username=? AND id<>?",
                    (req.web_username.strip(), row["id"])).fetchone()
    if dup:
        raise HTTPException(400, "网站账号已被占用")
    c.execute("UPDATE users SET web_username=?, password_hash=?, must_change_password=1 WHERE id=?",
              (req.web_username.strip(), hash_password(req.password), row["id"]))
    db.log_event("web_account_init", "pi",
                 f"{row['name']} -> 网站账号 {req.web_username.strip()}")
    return {"ok": True, "web_username": req.web_username.strip(),
            "name": row["name"], "role": row["role"]}


# ---------- 邮箱：注册 / 绑定 / 重置密码（web-only 分支） ----------
class SendCodeReq(BaseModel):
    email: str
    purpose: str   # register | bind | reset


@app.post("/api/v1/email/send-code")
def send_email_code(req: SendCodeReq, user: Optional[dict] = Depends(optional_user)):
    """发送邮箱验证码（任意域名）。错误提示统一，避免枚举账号。"""
    if req.purpose not in ("register", "bind", "reset"):
        raise HTTPException(400, "验证码用途非法")
    try:
        email = emailer.normalized_email(req.email)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ok, msg = emailer.can_send(email)
    if not ok:
        raise HTTPException(429, msg)
    c = db.conn()
    exists = c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if req.purpose == "register" and exists:
        raise HTTPException(400, "该邮箱已注册")
    if req.purpose == "bind" and exists and (not user or exists["id"] != user["id"]):
        raise HTTPException(400, "该邮箱已被绑定")
    if req.purpose == "reset":
        count = c.execute("SELECT COUNT(*) FROM users WHERE email=?", (email,)).fetchone()[0]
        if count == 0:
            raise HTTPException(400, "该邮箱未绑定账号")
        if count > 1:
            raise HTTPException(400, "该邮箱绑定多个账号，无法通过邮箱找回，请联系超管")
    try:
        emailer.send_code(email, req.purpose)
    except smtplib.SMTPException:
        raise HTTPException(502, "邮件发送失败，请稍后再试或联系管理员")
    return {"ok": True, "email": email}


class RegisterReq(BaseModel):
    name: str
    student_id: str
    room: str
    building: str = ""
    email: str
    code: str
    password: str


@app.post("/api/v1/web/register")
def web_register(req: RegisterReq):
    """邮箱验证码注册：任意邮箱可注册；学号用于登录，姓名作为网站显示名。"""
    name, room, building = req.name.strip(), req.room.strip(), req.building.strip()
    sid = req.student_id.strip()
    if not name or not room or not sid or not building:
        raise HTTPException(400, "姓名、学号、寝室号和楼宇不能为空")
    if not re.fullmatch(r"[0-9A-Za-z_-]{4,32}", sid):
        raise HTTPException(400, "学号格式不正确（4~32位数字或字母）")
    if not db.conn().execute("SELECT name FROM buildings WHERE name=?",
                             (building,)).fetchone():
        raise HTTPException(400, "楼宇不存在，请刷新后重选")
    if msg := validate_password(req.password):
        raise HTTPException(400, msg)
    try:
        email = emailer.normalized_email(req.email)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ok, msg = emailer.verify_code(email, req.code, "register")
    if not ok:
        raise HTTPException(400, msg)
    c = db.conn()
    if c.execute("SELECT id FROM users WHERE student_id=?", (sid,)).fetchone():
        raise HTTPException(400, "该学号已注册")
    if c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone():
        raise HTTPException(400, "该邮箱已注册")
    openid = f"web-{sid}"
    if c.execute("SELECT id FROM users WHERE openid=?", (openid,)).fetchone():
        openid = f"web-{sid}-{uuid.uuid4().hex[:6]}"
    cur = c.execute(
        "INSERT INTO users(openid,name,room,building,role,web_username,password_hash,"
        "email,student_id,email_verified,must_change_password) "
        "VALUES(?,?,?,?,'student',?,?,?,?,1,0)",
        (openid, name, room, building, name, hash_password(req.password), email, sid))
    user = public_user(dict(c.execute("SELECT * FROM users WHERE id=?",
                                      (cur.lastrowid,)).fetchone()))
    token = make_jwt(openid, "student", CFG["security"]["jwt_secret"],
                     CFG["security"]["jwt_expire_hours"])
    db.log_event("web_register", openid, f"{name} {room} 楼宇{building} 学号{sid}")
    return {"token": token, "role": "student", "user": user,
            "must_change_password": False}


class BindEmailReq(BaseModel):
    email: str
    code: str


@app.post("/api/v1/web/bind-email")
def web_bind_email(req: BindEmailReq, user: dict = Depends(me_dep)):
    """已有账号补绑邮箱（任意域名）：只写 email，不动学号、姓名寝室。"""
    try:
        email = emailer.normalized_email(req.email)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ok, msg = emailer.verify_code(email, req.code, "bind")
    if not ok:
        raise HTTPException(400, msg)
    c = db.conn()
    dup = c.execute("SELECT id FROM users WHERE email=? AND id<>?",
                    (email, user["id"])).fetchone()
    if dup:
        raise HTTPException(400, "该邮箱已被其他账号绑定")
    c.execute("UPDATE users SET email=?, email_verified=1 WHERE id=?",
              (email, user["id"]))
    db.log_event("web_bind_email", user["openid"], f"绑定邮箱 {email}")
    return {"ok": True, "email": email}


class ResetPasswordReq(BaseModel):
    email: str
    code: str
    new_password: str


@app.post("/api/v1/web/reset-password")
def web_reset_password(req: ResetPasswordReq):
    """忘记密码：邮箱验证码验证后设置新密码。"""
    if msg := validate_password(req.new_password):
        raise HTTPException(400, msg)
    try:
        email = emailer.normalized_email(req.email)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ok, msg = emailer.verify_code(email, req.code, "reset")
    if not ok:
        raise HTTPException(400, msg)
    matched = db.conn().execute(
        "SELECT id, openid FROM users WHERE email=?", (email,)).fetchall()
    if len(matched) != 1:
        raise HTTPException(400, "该邮箱未绑定账号或绑定多个账号，无法确认登录账号")
    row = matched[0]
    db.conn().execute("UPDATE users SET password_hash=?, must_change_password=0 WHERE id=?",
                      (hash_password(req.new_password), row["id"]))
    db.log_event("web_reset_password", row["openid"], "通过邮箱验证码重置密码")
    return {"ok": True}


@app.post("/api/v1/admin/users/{user_id}/reset-password")
def admin_reset_password(user_id: int, admin: dict = Depends(admin_dep)):
    """超管按账号 ID 重置密码：随机密码发到该账号邮箱，响应不回传。"""
    c = db.conn()
    row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    if not row["email"]:
        raise HTTPException(400, "该用户未绑定邮箱，无法邮件重置密码")
    # 保证含大写、小写、数字（规则校验见 auth.validate_password）
    alphabet_lower = string.ascii_lowercase
    chars = [secrets.choice(string.ascii_uppercase), secrets.choice(alphabet_lower),
             secrets.choice(string.digits)]
    chars += [secrets.choice(string.ascii_letters + string.digits + "!@#$%^&*") for _ in range(9)]
    secrets.SystemRandom().shuffle(chars)
    new_pw = "".join(chars)
    c.execute("UPDATE users SET password_hash=?, must_change_password=1 WHERE id=?",
              (hash_password(new_pw), user_id))
    emailer.send_random_password(row["email"], new_pw, row["web_username"] or "")
    db.log_event("admin_reset_password", admin["openid"],
                 f"user#{user_id} {row['name']} 随机密码已发至 {row['email']}")
    return {"ok": True, "email": row["email"],
            "detail": "新密码已发送到该用户邮箱，超管不可见"}


@app.get("/api/v1/me")
def me(user: dict = Depends(me_dep)):
    return {"user": user, "role": user["role"]}


class ProfileReq(BaseModel):
    name: str = ""
    room: str = ""


@app.put("/api/v1/me")
def update_me(req: ProfileReq, user: dict = Depends(me_dep)):
    """学生自助只能改姓名/寝室号；楼宇错了要联系超管。"""
    name, room = req.name.strip(), req.room.strip()
    if not name or not room:
        raise HTTPException(400, "姓名和寝室号都不能为空")
    c = db.conn()
    if user["role"] == "student":
        # 学生显示名跟姓名同步，管理页始终展示真实姓名
        c.execute("UPDATE users SET name=?, room=?, web_username=? WHERE id=?",
                  (name, room, name, user["id"]))
    else:
        c.execute("UPDATE users SET name=?, room=? WHERE id=?",
                  (name, room, user["id"]))
    db.log_event("profile_edit", user["openid"], f"{name} {room}")
    row = c.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    return {"user": public_user(dict(row))}


# ---------- 物品登记（共用）----------
class ItemReq(BaseModel):
    name: str
    expire_at: str = ""                  # 可选：直接指定存放至；留空按全局存放天数
    category: str = ""
    quantity: int = 1
    fridge_id: str = "fridge-01"


UNCLAIMED_OPENID = "unclaimed"


def user_quotas(user_id: int) -> tuple[int, int]:
    """返回 (最多存放类数, 每类最多件数)。"""
    row = db.conn().execute("SELECT quota, quota_per_class FROM users WHERE id=?",
                            (user_id,)).fetchone()
    quota = int(row["quota"] or 5) if row else 5
    per_class = int(row["quota_per_class"] or 8) if row else 8
    return quota, per_class


def enforce_quantity(role: str, user_id: int, quantity: int):
    if quantity < 1:
        raise HTTPException(400, "件数至少为 1 件")
    per_class = 8 if role != "student" else user_quotas(user_id)[1]
    if quantity > per_class:
        raise HTTPException(400, f"每类最多存放 {per_class} 件")


def enforce_quota(user_id: int, role: str, add_classes: int = 1):
    """学生同时在库（含待扫码确认）物品默认最多 5 类，超出需宿管/超管在账号里调额度。"""
    if role != "student":
        return
    c = db.conn()
    quota = user_quotas(user_id)[0]
    n = c.execute("SELECT COUNT(*) FROM items WHERE user_id=? "
                  "AND status IN ('active','awaiting_scan')", (user_id,)).fetchone()[0]
    if n + add_classes > quota:
        remaining = max(0, quota - n)
        raise HTTPException(400, f"最多存放 {quota} 类，当前已占 {n} 类，剩余 {remaining} 类；"
                                 f"本次需 {add_classes} 类，请联系宿管增加额度")


def ensure_unclaimed_user() -> dict:
    """触控屏登记时物品先挂在这个系统账号下，学生在小程序认领后转移。"""
    c = db.conn()
    row = c.execute("SELECT * FROM users WHERE openid=?", (UNCLAIMED_OPENID,)).fetchone()
    if not row:
        c.execute("INSERT INTO users(openid,name,room,role) VALUES(?,?,?,?)",
                  (UNCLAIMED_OPENID, "未认领", "-", "student"))
        row = c.execute("SELECT * FROM users WHERE openid=?", (UNCLAIMED_OPENID,)).fetchone()
    return dict(row)


async def new_item(name: str, category: str, quantity: int, keep_until: str,
                   fridge_id: str, user_id: int, actor: str, status: str = "active",
                   stored_at: str = "", group_id: str = "",
                   auto_print: bool = True) -> dict:
    if not name.strip():
        raise HTTPException(400, "物品名不能为空")
    try:
        keep_until = datetime.strptime(keep_until[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "存放至日期格式应为 YYYY-MM-DD")
    stored_at = (stored_at or date.today().isoformat())[:10]
    try:
        datetime.strptime(stored_at, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "存放日期格式应为 YYYY-MM-DD")
    bno = batch.batch_no(stored_at)
    code = gen_code()
    c = db.conn()
    cur = c.execute(
        "INSERT INTO items(code,user_id,fridge_id,name,category,quantity,stored_quantity,"
        "group_id,expire_at,status,stored_at,batch_no) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (code, user_id, fridge_id, name.strip(), category, quantity, quantity, group_id,
         keep_until, status, stored_at, bno))
    item_id = cur.lastrowid
    db.log_event("item_add", actor, f"{code} {name} 存放至{keep_until} 编号{bno}")
    print_status = "disabled"          # 未配置方案B本机派 API
    if auto_print and PI_LOCAL:
        try:
            async with httpx.AsyncClient(timeout=5) as cl:
                owner = c.execute("SELECT name, room FROM users WHERE id=?",
                                  (user_id,)).fetchone()
                rr = await cl.post(f"{PI_LOCAL}/api/print", json={
                    "code": code, "name": name, "batch_no": str(bno),
                    "keep_until": keep_until, "owner_name": owner["name"] if owner else "",
                    "room": owner["room"] if owner else ""})
                print_status = "queued" if rr.status_code == 200 else "failed"
        except Exception:
            print_status = "pi_unreachable"
    return {"item_id": item_id, "code": code, "batch_no": bno, "keep_until": keep_until,
            "stored_at": stored_at, "group_id": group_id,
            "color": colors.color_of(keep_until, WARN_DAYS), "print": print_status}


# ---------- 学生：补录登记（主入口在触控屏）+ 我的物品 ----------
def _building_fridge(user: dict, fallback: str) -> str:
    """学生自助登记走自己楼宇的冰箱；未分楼时沿用请求里的 fridge_id。"""
    if user.get("building"):
        row = db.conn().execute("SELECT fridge_id FROM buildings WHERE name=?",
                                (user["building"],)).fetchone()
        if row:
            return row["fridge_id"]
    return fallback


def _fridge_building(fridge_id: str) -> str:
    row = db.conn().execute("SELECT name FROM buildings WHERE fridge_id=?",
                            (fridge_id,)).fetchone()
    return row["name"] if row else ""


def _fix_building_by_fridge(user: dict, fridge_id: str) -> None:
    """学生实际登记时以其冰箱所在楼宇为准修正档案楼宇：
    注册页选的楼宇只是初始值，登记会覆盖；宿管仍可「改楼」兜底。"""
    if user.get("role") != "student":
        return
    b = _fridge_building(fridge_id)
    if not b or b == (user.get("building") or ""):
        return
    db.conn().execute("UPDATE users SET building=? WHERE id=?", (b, user["id"]))
    db.log_event("building_corrected", user["openid"],
                 f"{user.get('building') or '未分楼'} -> {b}（登记冰箱 {fridge_id}）")
    user["building"] = b


@app.post("/api/v1/items")
async def create_item(req: ItemReq, user: dict = Depends(me_dep)):
    fridge_id = _building_fridge(user, req.fridge_id)
    if user["role"] == "student" and fridge_locked(fridge_id):
        raise HTTPException(403, "本楼冰箱已暂停学生存入，请先登记排队")
    enforce_quantity(user["role"], user["id"], req.quantity)
    enforce_quota(user["id"], user["role"])
    keep = req.expire_at or batch.keep_until(date.today(), storage_days())
    return await new_item(req.name, req.category, req.quantity, keep,
                          fridge_id, user["id"], user["openid"])


@app.post("/api/v1/items/{code}/claim")
async def claim_item(code: str, user: dict = Depends(me_dep)):
    """认领触控屏登记的未认领物品（扫码或输码）。"""
    row = db.conn().execute("SELECT * FROM items WHERE code=?", (code.strip(),)).fetchone()
    if not row:
        raise HTTPException(404, "标签编码不存在")
    if row["status"] in ("taken_out", "removed"):
        raise HTTPException(400, "物品已归档，无法认领")
    if row["status"] == "awaiting_scan":
        raise HTTPException(400, "物品还没完成入库（未扫码贴标），稍后再认领")
    if row["status"] == "cancelled":
        raise HTTPException(400, "该标签登记已作废")
    un = ensure_unclaimed_user()
    if row["user_id"] == user["id"]:
        return {"ok": True, "msg": "已是你的物品", "item_id": row["id"], "name": row["name"]}
    if row["user_id"] != un["id"]:
        owner = db.conn().execute("SELECT name FROM users WHERE id=?", (row["user_id"],)).fetchone()
        raise HTTPException(400, f"该物品已有主人（{owner['name'] if owner else '他人'}）")
    enforce_quota(user["id"], user["role"], add_classes=1)
    db.conn().execute("UPDATE items SET user_id=?, status='active' WHERE id=?",
                      (user["id"], row["id"]))
    db.log_event("item_claim", user["openid"], f"{row['code']} {row['name']} 认领入个人台账")
    return {"ok": True, "item_id": row["id"], "name": row["name"]}


@app.get("/api/v1/items/mine")
def my_items(user: dict = Depends(me_dep)):
    items = rows("SELECT * FROM items WHERE user_id=? AND status='active'", (user["id"],))
    return {"items": volume.attach(colors.decorate(items, WARN_DAYS)), "warn_days": WARN_DAYS}


@app.get("/api/v1/items/{item_id}/unlock")
def unlock_status(item_id: int, user: dict = Depends(me_dep)):
    item = db.conn().execute("SELECT user_id FROM items WHERE id=?", (item_id,)).fetchone()
    if not item:
        raise HTTPException(404, "物品不存在")
    if user["role"] == "student" and item["user_id"] != user["id"]:
        raise HTTPException(403, "只能查看自己的物品")
    row = db.conn().execute(
        "SELECT status,result_reason,acked_at FROM unlock_commands "
        "WHERE item_id=? ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
    return dict(row) if row else {"status": "none"}


@app.post("/api/v1/items/{code}/unlock")
def request_unlock(code: str, user: dict = Depends(me_dep)):
    """取出开锁：物品主人或宿管/超管凭标签编码发起，复用一次性令牌轮询链路。"""
    row = db.conn().execute("SELECT * FROM items WHERE code=?", (code.strip(),)).fetchone()
    if not row:
        raise HTTPException(404, "标签编码不存在")
    if row["status"] != "active":
        raise HTTPException(400, "物品不在库（已取出登记或已清理）")
    if user["role"] == "student" and row["user_id"] != user["id"]:
        raise HTTPException(403, "只能取出自己的物品")
    ts = int(time.time())
    token = sign_unlock(row["code"], ts, PI_SECRET)
    db.conn().execute(
        "INSERT INTO unlock_commands(item_id,fridge_id,code,ts,token,actor) VALUES(?,?,?,?,?,?)",
        (row["id"], row["fridge_id"], row["code"], ts, token, user["openid"]))
    db.log_event("takeout_unlock", user["openid"], f"{row['code']} {row['name']}")
    return {"ok": True, "item_id": row["id"], "code": row["code"]}


@app.get("/api/v1/items/{item_id}/qr")
def item_qr(item_id: int, user: dict = Depends(me_dep)):
    """学生手机屏幕出示物品二维码，对准冰箱触控屏摄像头即可取出。"""
    row = db.conn().execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "物品不存在")
    if user["role"] == "student" and row["user_id"] != user["id"]:
        raise HTTPException(403, "只能出示自己的物品")
    import io
    import base64
    from qrcode import QRCode
    q = QRCode(box_size=10, border=2)
    q.add_data(row["code"])
    buf = io.BytesIO()
    q.make_image(fill_color="black", back_color="white").save(buf, "PNG")
    return {"code": row["code"], "name": row["name"],
            "png_base64": base64.b64encode(buf.getvalue()).decode()}


# ---------- 宿管：全部存放 + 手动提醒 ----------
@app.get("/api/v1/items")
def all_items(color: Optional[str] = Query(None), status: str = "active",
              q: Optional[str] = Query(None), sort: str = "urgency",
              building: Optional[str] = Query(None),
              escalated: Optional[int] = Query(None),
              _: dict = Depends(manager_dep)):
    where, args = "i.status=?", [status]
    if status == "archived":
        where, args = "i.status IN ('taken_out','removed')", []
    if escalated:
        where += " AND i.escalated=1"
    if building:
        where += " AND i.fridge_id IN (SELECT fridge_id FROM buildings WHERE name=?)"
        args.append(building)
    if q:
        where += " AND (i.name LIKE ? OR u.name LIKE ? OR u.room LIKE ?)"
        like = f"%{q}%"; args += [like, like, like]
    items = rows("SELECT i.*, u.name AS owner_name, u.room AS owner_room "
                 f"FROM items i JOIN users u ON u.id=i.user_id WHERE {where}", args)
    items = volume.attach(colors.decorate(items, WARN_DAYS))
    if color:
        items = [it for it in items if it["color"] == color]
    if sort == "expire":
        items.sort(key=lambda x: x.get("expire_at") or "9999-12-31")
    elif sort == "created":
        items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    elif sort == "volume":
        items.sort(key=lambda x: x.get("vol_est_ml") or 0, reverse=True)
    # sort=urgency：沿用 decorate 的 红→黄→绿、到期日升序
    esc_count = db.conn().execute(
        "SELECT COUNT(*) FROM items WHERE status='active' AND escalated=1").fetchone()[0]
    return {"items": items, "warn_days": WARN_DAYS, "escalated_count": esc_count,
            "counts": {c: sum(1 for it in items if it["color"] == c)
                       for c in ("red", "yellow", "green")}}


async def do_remind(item_ids: list[int] | None = None, colors_want: list[str] | None = None,
                    actor_id: int | None = None, channel: str = "subscribe",
                    building: str = "") -> dict:
    c = db.conn()
    fridge_sql = (" AND i.fridge_id IN (SELECT fridge_id FROM buildings WHERE name=?)",
                  [building]) if building else ("", [])
    if item_ids:
        ph = ",".join("?" * len(item_ids))
        sel = rows(f"SELECT i.*, u.openid AS owner_openid, u.name AS owner_name, "
                   f"u.email AS owner_email, u.email_verified AS owner_email_verified "
                   f"FROM items i JOIN users u ON u.id=i.user_id "
                   f"WHERE i.id IN ({ph}) AND i.status='active'{fridge_sql[0]}",
                   (*item_ids, *fridge_sql[1]))
    else:
        want = set(colors_want) or {"red", "yellow"}
        sel = rows("SELECT i.*, u.openid AS owner_openid, u.name AS owner_name, "
                   "u.email AS owner_email, u.email_verified AS owner_email_verified "
                   "FROM items i JOIN users u ON u.id=i.user_id "
                   f"WHERE i.status='active'{fridge_sql[0]}", fridge_sql[1])
        sel = [it for it in sel if colors.color_of(it["expire_at"], WARN_DAYS) in want]
    results = []
    for it in sel:
        color = colors.color_of(it["expire_at"], WARN_DAYS)
        label = colors.label(color)
        owner = {"email": it.get("owner_email"),
                 "email_verified": it.get("owner_email_verified")}
        deadline = (datetime.strptime(it["expire_at"][:10], "%Y-%m-%d").date()
                    + timedelta(days=1)).isoformat()
        body = (f"{it.get('owner_name') or '同学'}，你的物品「{it['name']}」存放至 {it['expire_at']}，"
                f"请于{deadline}中午十二点前到冰箱取出。\n"
                f"超期未取将由宿管清理并邮件通知你。")
        ok, msg = await _mail_user(owner, f"寝室冰箱 - 「{it['name']}」{label}", body)
        c.execute("INSERT INTO reminders(item_id,user_id,actor_id,channel,status,detail) "
                  "VALUES(?,?,?,?,?,?)",
                  (it["id"], it["user_id"], actor_id, channel,
                   "sent" if ok else "skipped", msg))
        results.append({"item_id": it["id"], "name": it["name"],
                        "owner": it["owner_name"], "color": color, "sent": ok, "msg": msg})
    return {"total": len(results), "sent": sum(1 for r in results if r["sent"]), "results": results}


class RemindReq(BaseModel):
    item_ids: list[int] = []
    colors: list[str] = []          # item_ids 为空时，按颜色批量提醒（默认红+黄）
    building: str = ""              # 只提醒某栋楼（宿管页"提醒本楼"）


@app.post("/api/v1/reminders")
async def send_reminders(req: RemindReq, actor: dict = Depends(manager_dep)):
    d = await do_remind(item_ids=req.item_ids or None, colors_want=req.colors,
                        actor_id=actor["id"], building=req.building.strip())
    db.log_event("remind", actor["openid"], f"批量提醒 {d['total']} 件")
    return d


@app.post("/api/v1/reminders/preexpire")
async def send_preexpire_reminders(actor: dict = Depends(manager_dep)):
    """立即补发「到期前 1 天」邮件；自动调度每小时也会跑，同一物品+日期只发一次。"""
    n = await run_preexpire_reminders()
    db.log_event("preexpire_manual", actor["openid"], f"{n} 件")
    return {"total": n}


@app.get("/api/v1/email-readiness")
def email_readiness(building: str = "", _: dict = Depends(manager_dep)):
    """通知只走邮件：列出缺邮箱/未验证的账号，宿管页据此提示学生补齐。"""
    no_mail = "(email IS NULL OR email='' OR email_verified=0 OR email_verified IS NULL)"
    # 排除系统占位账号「未认领」：它挂的是宿管代登记的无主物品，不是真人
    sql = ("SELECT id,name,room,building,student_id,email FROM users "
           f"WHERE role='student' AND openid<>? AND {no_mail}")
    args: list = [UNCLAIMED_OPENID]
    if building.strip():
        sql += " AND building=?"
        args.append(building.strip())
    missing = [{"id": u["id"], "name": u["name"], "room": u["room"],
                "building": u.get("building") or "", "student_id": u.get("student_id") or "",
                "reason": "未验证" if (u.get("email") or "").strip() else "未绑定"}
               for u in rows(sql, args)]
    mgr_missing = [{"id": u["id"], "name": u["name"],
                    "reason": "未验证" if (u.get("email") or "").strip() else "未绑定"}
                   for u in rows("SELECT id,name,email FROM users "
                                 f"WHERE role IN ('manager','admin') AND {no_mail}")]
    return {"missing": missing, "count": len(missing), "managers_missing": mgr_missing}


def take_from_item(c, row, actor: str, qty: int = 1, value: str = "",
                   token: str = "") -> dict:
    """按件取出：quantity 减到 0 才归档。token 保证同一开锁指令重复确认只扣一次。"""
    remaining = max(0, int(row["quantity"] or 1))
    stored = max(remaining, int(row["stored_quantity"] or remaining))
    current = {"ok": True, "status": row["status"], "quantity": remaining,
               "stored_quantity": stored, "taken_qty": 0}
    if remaining <= 0:
        return {**current, "already": True}
    token = (token or "")[:64]
    if token and (row["last_take_token"] or "") == token:
        return {**current, "already": True}
    mode = (value or "").strip()
    if mode == "all":
        take = remaining
    else:
        if mode and mode != "one":
            try:
                qty = int(mode)
            except ValueError:
                raise HTTPException(400, "取出件数格式错误")
        take = min(max(1, int(qty or 1)), remaining)
    left = remaining - take
    if left <= 0:
        c.execute("UPDATE items SET quantity=0, status='taken_out', escalated=0, "
                  "last_take_token=? WHERE id=?", (token, row["id"]))
        status = "taken_out"
    else:
        c.execute("UPDATE items SET quantity=?, last_take_token=? WHERE id=?",
                  (left, token, row["id"]))
        status = row["status"]
    db.log_event("item_taken", actor,
                 f"{row['code']} {row['name']} 取{take}件 剩{left}")
    return {"ok": True, "status": status, "quantity": left,
            "stored_quantity": stored, "taken_qty": take}


# ---------- 物品操作：本人（标记取出/改到期日）+ 宿管（待认领流转/清理留痕）----------
class ItemActionReq(BaseModel):
    action: str                        # taken | rename | expire | pending_claim | removed | restore
    photo: str = ""                    # 处理照片 URL（如 /photos/xxx.jpg，可选）
    note: str = ""                     # 备注：谁处理、公示期等
    value: str = ""                    # expire=日期；taken=one/all 或数字件数
    qty: int = 1                       # taken 时取几件
    token: str = ""                    # taken 幂等令牌


@app.get("/api/v1/items/by-code/{code}")
def item_by_code(code: str, _: dict = Depends(manager_dep)):
    """宿管扫标签码清理前查询详情；只给宿管+，普通学生不能扫别人标签查详情。"""
    c = db.conn()
    row = c.execute(
        "SELECT i.*, u.name AS owner_name, u.room AS owner_room "
        "FROM items i JOIN users u ON u.id=i.user_id WHERE i.code=?",
        (code.strip().upper(),)).fetchone()
    if not row:
        raise HTTPException(404, "标签编码不存在")
    item = colors.decorate([dict(row)], WARN_DAYS)[0]
    return item


class CleanExpiredReq(BaseModel):
    building: str = ""          # 只清理某楼；留空=全部楼宇


@app.post("/api/v1/items/clean-expired")
async def clean_expired(req: CleanExpiredReq, user: dict = Depends(manager_dep)):
    """一键清理当天（存放至早于今天）在库物品：归档 + 逐件邮件通知主人。"""
    today = date.today().isoformat()
    building_sql = (" AND i.fridge_id IN (SELECT fridge_id FROM buildings WHERE name=?)"
                    if req.building.strip() else "")
    args = [today] + ([req.building.strip()] if req.building.strip() else [])
    items = rows("SELECT i.*, u.name AS owner_name, u.email AS owner_email, "
                 "u.email_verified AS owner_email_verified "
                 "FROM items i JOIN users u ON u.id=i.user_id "
                 "WHERE i.status IN ('active','pending_claim') AND i.expire_at < ?"
                 + building_sql, args)
    unclaimed_id = ensure_unclaimed_user()["id"]
    results = []
    for it in items:
        db.conn().execute("UPDATE items SET status='removed', escalated=0 WHERE id=?", (it["id"],))
        db.log_event("item_removed", user["openid"],
                     f"{it['code']} {it['name']} 一键清理过期 building={req.building}")
        if it["user_id"] == unclaimed_id:
            results.append({"id": it["id"], "code": it["code"], "name": it["name"],
                            "mail": {"sent": False, "msg": "无主物品，没有可提醒的学生"}})
            continue
        ok, msg = await _mail_cleaned(it)
        results.append({"id": it["id"], "code": it["code"], "name": it["name"],
                        "mail": {"sent": ok, "msg": msg}})
    db.log_event("clean_expired", user["openid"], f"{len(results)} 件")
    return {"total": len(results), "sent": sum(1 for r in results if r["mail"]["sent"]),
            "results": results}


@app.post("/api/v1/items/{item_id}/action")
async def item_action(item_id: int, req: ItemActionReq, user: dict = Depends(me_dep)):
    c = db.conn()
    row = c.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "物品不存在")
    is_manager = user["role"] in ("manager", "admin")
    is_owner = row["user_id"] == user["id"]

    if req.action == "taken":          # 学生本人（或宿管代操作）：按件取出
        if not (is_owner or is_manager):
            raise HTTPException(403, "只能操作自己的物品")
        if row["status"] not in ("active", "pending_claim"):
            raise HTTPException(400, "物品不在库")
        if not (1 <= int(req.qty or 1) <= 50):
            raise HTTPException(400, "取出件数需在 1~50 之间")
        return take_from_item(c, row, user["openid"], req.qty, req.value, req.token)

    if req.action == "rename":         # 学生本人（或宿管）：改名
        if not (is_owner or is_manager):
            raise HTTPException(403, "只能操作自己的物品")
        new_name = req.value.strip()
        if not new_name or len(new_name) > 30:
            raise HTTPException(400, "物品名需为 1~30 字")
        c.execute("UPDATE items SET name=? WHERE id=?", (new_name, item_id))
        db.log_event("item_rename", user["openid"],
                     f"{row['code']} {row['name']} -> {new_name}")
        return {"ok": True, "name": new_name}

    if req.action == "expire":         # 存放至只有超管能改（学生取出后重新存放即可）
        if user["role"] != "admin":
            raise HTTPException(403, "存放至仅超级管理员可修改")
        try:
            new_date = datetime.strptime(req.value[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "到期日格式应为 YYYY-MM-DD")
        c.execute("UPDATE items SET expire_at=? WHERE id=?", (new_date, item_id))
        c.execute("UPDATE items SET escalated=0 WHERE id=?", (item_id,))
        db.log_event("item_expire_edit", user["openid"],
                     f"{row['code']} {row['name']} {row['expire_at']} -> {new_date}")
        return {"ok": True, "expire_at": new_date}

    if not is_manager:
        raise HTTPException(403, "需要宿管权限")
    target = {"pending_claim": "pending_claim", "removed": "removed", "restore": "active"}
    if req.action not in target:
        raise HTTPException(400, "非法操作")
    old_status = row["status"]
    if req.action == "restore":
        stored = max(1, int(row["stored_quantity"] or row["quantity"] or 1))
        c.execute("UPDATE items SET status=?, quantity=?, last_take_token='' WHERE id=?",
                  (target[req.action], stored, item_id))
    else:
        c.execute("UPDATE items SET status=? WHERE id=?", (target[req.action], item_id))
    c.execute("UPDATE items SET escalated=0 WHERE id=?", (item_id,))
    db.log_event(f"item_{req.action}", user["openid"],
                 f"{row['code']} {row['name']} photo={req.photo} note={req.note}")
    resp = {"ok": True, "status": target[req.action]}
    if req.action == "removed" and old_status != "removed":
        # 依规清理后自动邮件通知主人；无主物品没有收件人，不发也不报错
        fresh = c.execute(
            "SELECT i.*, u.name AS owner_name, u.email AS owner_email, "
            "u.email_verified AS owner_email_verified FROM items i "
            "JOIN users u ON u.id=i.user_id WHERE i.id=?", (item_id,)).fetchone()
        if fresh["user_id"] != ensure_unclaimed_user()["id"]:
            ok, msg = await _mail_cleaned(fresh)
            resp["mail"] = {"sent": ok, "msg": msg}
    return resp


class ItemQuantityReq(BaseModel):
    quantity: int                      # 剩余件数；0=归档保留记录


@app.post("/api/v1/items/{item_id}/quantity")
def set_item_quantity(item_id: int, req: ItemQuantityReq,
                      user: dict = Depends(manager_dep)):
    """宿管/超管修正当前剩余件数；不改原始存入件数，归零自动归档。"""
    c = db.conn()
    row = c.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "物品不存在")
    if row["status"] not in ("active", "pending_claim"):
        raise HTTPException(400, "只能修改在库/待认领物品件数")
    stored = max(1, int(row["stored_quantity"] or row["quantity"] or 1))
    if not (0 <= req.quantity <= stored):
        raise HTTPException(400, f"件数需在 0~{stored} 之间")
    old = int(row["quantity"] or 1)
    if req.quantity == 0:
        c.execute("UPDATE items SET quantity=0, status='taken_out', escalated=0 WHERE id=?",
                  (item_id,))
        status = "taken_out"
    else:
        c.execute("UPDATE items SET quantity=? WHERE id=?", (req.quantity, item_id))
        status = row["status"]
    db.log_event("item_quantity_edit", user["openid"],
                 f"{row['code']} {row['name']} {old}->{req.quantity}件")
    return {"ok": True, "status": status, "quantity": req.quantity,
            "stored_quantity": stored}


# ---------- 宿管：容量与体积修正 ----------
def _capacity_key(fridge_id: str) -> str:
    return f"capacity_ml:{fridge_id}"


@app.get("/api/v1/capacity")
def get_capacity(fridge_id: str = Query("fridge-01"), user: dict = Depends(me_dep)):
    ph = ",".join("?" * len(volume.STOCK_STATUSES))
    items = rows(f"SELECT * FROM items WHERE status IN ({ph}) AND fridge_id=?",
                 (*volume.STOCK_STATUSES, fridge_id))
    used = sum(volume.est_ml(it) for it in items)
    cap = int(db.get_setting(_capacity_key(fridge_id),
                             db.get_setting("capacity_ml", str(DEFAULT_CAPACITY_ML))))
    return {"capacity_ml": cap, "used_ml": used, "item_count": len(items),
            "fridge_id": fridge_id,
            "util_pct": round(used * 100.0 / cap, 1) if cap else 0.0}


class CapacityReq(BaseModel):
    capacity_ml: int
    fridge_id: str = "fridge-01"


@app.post("/api/v1/capacity")
def set_capacity(req: CapacityReq, user: dict = Depends(manager_dep)):
    if not (1000 <= req.capacity_ml <= 2_000_000):
        raise HTTPException(400, "容量需在 1L~2000L 之间")
    db.set_setting(_capacity_key(req.fridge_id), req.capacity_ml)
    db.log_event("capacity_set", user["openid"], f"{req.fridge_id} -> {req.capacity_ml} mL")
    return {"ok": True, "capacity_ml": req.capacity_ml, "fridge_id": req.fridge_id}


class VolumeReq(BaseModel):
    volume_ml: int                        # 0 = 恢复按类别估算


@app.post("/api/v1/items/{item_id}/volume")
def set_volume(item_id: int, req: VolumeReq, user: dict = Depends(manager_dep)):
    if not (0 <= req.volume_ml <= 100_000):
        raise HTTPException(400, "单件体积请在 0~100L 之间（0=按类别估算）")
    row = db.conn().execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "物品不存在")
    db.conn().execute("UPDATE items SET volume_ml=? WHERE id=?",
                      (req.volume_ml or None, item_id))
    db.log_event("volume_fix", user["openid"],
                 f"{row['code']} {row['name']} -> {req.volume_ml} mL")
    return {"ok": True}


# ---------- 宿管：拍照批量盘点 ----------
def _store_photo(name: str, img):
    """照片双写：MySQL（云端持久，发布不丢）+ 本地文件（派上/开发环境直读）。"""
    try:
        cv2.imwrite(str(PHOTO_DIR / name), img)
    except Exception:
        pass
    ok, buf = cv2.imencode(".jpg", img)
    if ok:
        db.save_photo(name, buf.tobytes())


_PHOTO_NAME_RE = re.compile(r"^[\w.\-]{1,128}$")


@app.get("/photos/{name}")
def get_photo(name: str):
    if not _PHOTO_NAME_RE.match(name):
        raise HTTPException(400, "非法照片名")
    blob = db.load_photo(name)
    if blob is None:
        f = PHOTO_DIR / name
        if f.exists():
            blob = f.read_bytes()
    if blob is None:
        raise HTTPException(404, "照片不存在或已过期清理")
    return Response(content=blob, media_type="image/jpeg")


def _stocktake_core(img, name: str, fridge_id: str, user: dict) -> dict:
    detector = cv2.QRCodeDetector()

    def decode_all(im):
        try:
            ok, decoded, _, _ = detector.detectAndDecodeMulti(im)
            return {c.strip() for c in decoded if ok and c and c.strip()}
        except Exception as e:
            print(f"[stocktake] QR 解码异常: {e}")
            return set()

    # 两遍扫描：原图 + 2x 放大图，合并结果（冰箱实拍中小而模糊的标签更易命中）
    codes = decode_all(img)
    big = cv2.resize(img, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    codes |= decode_all(big)

    sql = ("SELECT i.*, u.name AS owner_name, u.room AS owner_room "
           "FROM items i JOIN users u ON u.id=i.user_id WHERE i.status='active'")
    args: list = []
    if fridge_id:
        sql += " AND i.fridge_id=?"
        args.append(fridge_id)
    active = colors.decorate(rows(sql, args), WARN_DAYS)
    found = [it for it in active if it["code"] in codes]
    missing = [it for it in active if it["code"] not in codes]
    unknown = codes - {it["code"] for it in active}   # 照片里有但台账没有 -> 无登记物品
    db.log_event("stocktake", user["openid"],
                 f"识别{len(found)} 未见{len(missing)} 无登记{len(unknown)} 照片{name}")

    # 顺带清理过期盘点照片（库+本地文件）
    db.delete_old_photos(STOCK_KEEP_DAYS)
    cutoff = time.time() - STOCK_KEEP_DAYS * 86400
    for f in PHOTO_DIR.glob("stocktake_*"):
        if f.stat().st_mtime < cutoff:
            f.unlink(missing_ok=True)

    def brief(it):
        return {k: it[k] for k in ("id", "code", "name", "owner_name", "owner_room",
                                   "expire_at", "color", "color_label")}
    return {"photo_url": f"/photos/{name}", "total_in_photo_qr": len(codes),
            "found": [brief(it) for it in found],
            "missing": [brief(it) for it in missing],
            "unknown_codes": sorted(unknown)}


@app.post("/api/v1/stocktake")
async def stocktake(file: UploadFile = File(...), fridge_id: str = Form(""),
                    user: dict = Depends(manager_dep)):
    raw = np.frombuffer(await file.read(), np.uint8)
    img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(400, "图片无法解析")
    name = f"stocktake_{int(time.time())}_{uuid.uuid4().hex[:6]}.jpg"
    _store_photo(name, img)
    return _stocktake_core(img, name, fridge_id, user)


class StocktakeB64Req(BaseModel):
    image_b64: str
    fridge_id: str = ""


@app.post("/api/v1/stocktake_b64")
async def stocktake_b64(req: StocktakeB64Req, user: dict = Depends(manager_dep)):
    """小程序云托管 callContainer 通道：图片走 base64 JSON（不支持 multipart 上传）。"""
    import base64
    try:
        raw = base64.b64decode(req.image_b64)
    except Exception:
        raise HTTPException(400, "图片数据无效")
    if not raw or len(raw) > 8 * 1024 * 1024:
        raise HTTPException(400, "图片过大或为空")
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(400, "图片无法解析")
    name = f"stocktake_{int(time.time())}_{uuid.uuid4().hex[:6]}.jpg"
    _store_photo(name, img)
    return _stocktake_core(img, name, req.fridge_id, user)


# ---------- 账号管理（列表对宿管开放：按楼筛学生、改姓名寝室；角色/改楼/额度仍分权） ----------
@app.get("/api/v1/users")
def list_users(q: Optional[str] = Query(None), building: Optional[str] = Query(None),
               _: dict = Depends(manager_dep)):
    sql, args = "SELECT * FROM users WHERE openid<>?", [UNCLAIMED_OPENID]
    if building:
        sql += " AND building=?"; args.append(building)
    if q:
        sql += " AND (name LIKE ? OR room LIKE ?)"
        like = f"%{q}%"; args += [like, like]
    return {"users": rows(sql + " ORDER BY id", args)}


class UserProfileReq(BaseModel):
    name: str
    room: str


@app.post("/api/v1/users/{user_id}/profile")
def set_user_profile(user_id: int, req: UserProfileReq,
                     mgr: dict = Depends(manager_dep)):
    """宿管代学生更正姓名/寝室号（改楼不在这里，超管专用）。"""
    name, room = req.name.strip(), req.room.strip()
    if not name or not room:
        raise HTTPException(400, "姓名和寝室号都不能为空")
    row = db.conn().execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    db.conn().execute("UPDATE users SET name=?, room=? WHERE id=?", (name, room, user_id))
    db.log_event("user_profile_fix", mgr["openid"],
                 f"user#{user_id} -> {name} {room}")
    return {"ok": True}


class UserBuildingReq(BaseModel):
    building: str


@app.post("/api/v1/users/{user_id}/building")
def set_user_building(user_id: int, req: UserBuildingReq,
                      mgr: dict = Depends(manager_dep)):
    """楼宇更正通道（宿管/超管）：登记会自动按冰箱所属楼修正，仍有错时人工兜底。
    只改归属，已在库物品留在原冰箱。"""
    building = req.building.strip()
    if not db.conn().execute("SELECT name FROM buildings WHERE name=?", (building,)).fetchone():
        raise HTTPException(400, "楼宇不存在")
    row = db.conn().execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    db.conn().execute("UPDATE users SET building=? WHERE id=?", (building, user_id))
    db.log_event("user_building_change", mgr["openid"],
                 f"user#{user_id} {row['name']} {row['building'] or '(未分楼)'} -> {building}")
    return {"ok": True}


class RoleReq(BaseModel):
    role: str


@app.post("/api/v1/users/{user_id}/role")
def set_role(user_id: int, req: RoleReq, admin: dict = Depends(admin_dep)):
    if req.role not in ("student", "manager", "admin"):
        raise HTTPException(400, "非法角色")
    if user_id == admin["id"]:
        raise HTTPException(400, "不能修改自己的角色（防止自锁）")
    if not db.conn().execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone():
        raise HTTPException(404, "用户不存在")
    db.conn().execute("UPDATE users SET role=? WHERE id=?", (req.role, user_id))
    db.log_event("role_change", admin["openid"], f"user#{user_id} -> {req.role}")
    return {"ok": True}


class QuotaReq(BaseModel):
    quota: Optional[int] = None
    quota_per_class: Optional[int] = None


@app.post("/api/v1/users/{user_id}/quota")
def set_quota(user_id: int, req: QuotaReq, user: dict = Depends(manager_dep)):
    if req.quota is None and req.quota_per_class is None:
        raise HTTPException(400, "请至少提供类数或每类件数额度")
    if req.quota is not None and not (1 <= req.quota <= 50):
        raise HTTPException(400, "类数额度需在 1~50 之间")
    if req.quota_per_class is not None and not (1 <= req.quota_per_class <= 50):
        raise HTTPException(400, "每类件数额度需在 1~50 之间")
    c = db.conn()
    row = c.execute("SELECT quota, quota_per_class FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    final_quota = req.quota if req.quota is not None else (row["quota"] or 5)
    final_per = (req.quota_per_class if req.quota_per_class is not None
                 else (row["quota_per_class"] or 8))
    c.execute("UPDATE users SET quota=?, quota_per_class=? WHERE id=?",
              (final_quota, final_per, user_id))
    db.log_event("quota_set", user["openid"],
                 f"user#{user_id} -> {final_quota} 类 · 每类 {final_per} 件")
    return {"ok": True, "quota": final_quota, "quota_per_class": final_per}


class AdminEditUserReq(BaseModel):
    name: Optional[str] = None
    room: Optional[str] = None
    building: Optional[str] = None
    role: Optional[str] = None
    quota: Optional[int] = None
    quota_per_class: Optional[int] = None
    email: Optional[str] = None
    student_id: Optional[str] = None
    web_username: Optional[str] = None
    phone: Optional[str] = None
    email_verified: Optional[int] = None


@app.post("/api/v1/admin/users/{user_id}/edit")
def admin_edit_user(user_id: int, req: AdminEditUserReq,
                    admin: dict = Depends(admin_dep)):
    """超管改任意用户信息（密码除外，密码只能邮件重置）。只更新显式传入的字段。"""
    c = db.conn()
    row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    data = req.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(400, "没有要修改的字段")
    allowed = {"name", "room", "building", "role", "quota", "quota_per_class", "email",
               "student_id", "web_username", "phone", "email_verified"}
    data = {k: v for k, v in data.items() if k in allowed}
    if "role" in data and data["role"] not in ("student", "manager", "admin"):
        raise HTTPException(400, "非法角色")
    if "role" in data and user_id == admin["id"] and data["role"] != row["role"]:
        raise HTTPException(400, "不能修改自己的角色（防止自锁）")
    if "quota" in data and not (1 <= data["quota"] <= 50):
        raise HTTPException(400, "类数额度需在 1~50 之间")
    if "quota_per_class" in data and not (1 <= data["quota_per_class"] <= 50):
        raise HTTPException(400, "每类件数额度需在 1~50 之间")
    if "building" in data and data["building"] and not c.execute(
            "SELECT name FROM buildings WHERE name=?", (data["building"],)).fetchone():
        raise HTTPException(400, "楼宇不存在")
    if "email" in data:
        try:
            data["email"] = emailer.normalized_admin_email(data["email"])
        except ValueError as e:
            raise HTTPException(400, str(e))
        if data["email"] != (row["email"] or ""):
            data["email_verified"] = 0     # 换邮箱必须重新验证，同批传入的标记也作废
    if "email_verified" in data:
        if data["email_verified"] not in (0, 1):
            raise HTTPException(400, "邮箱验证标记非法")
        if data["email_verified"] and not (data.get("email", row["email"]) or "").strip():
            raise HTTPException(400, "账号没有邮箱，无法标记已验证")
    for field in ("student_id", "web_username"):
        if field in data:
            data[field] = (data[field] or "").strip() or None
        if field in data and data[field]:
            if field == "web_username" and data.get("role", row["role"]) == "student":
                continue        # 学生显示名允许重名，登录凭据是学号
            dup = c.execute(f"SELECT id FROM users WHERE {field}=? AND id<>?",
                            (data[field], user_id)).fetchone()
            if dup:
                raise HTTPException(400, f"{field} 已被其他账号占用")
    sets, args = [], []
    for k, v in data.items():
        sets.append(f"{k}=?")
        args.append(v.strip() if isinstance(v, str) else v)
    args.append(user_id)
    c.execute(f"UPDATE users SET {','.join(sets)} WHERE id=?", args)
    db.log_event("admin_edit_user", admin["openid"],
                 f"user#{user_id} 改 {','.join(sorted(data))}")
    return {"ok": True, "user": public_user(dict(c.execute(
        "SELECT * FROM users WHERE id=?", (user_id,)).fetchone()))}


@app.get("/api/v1/debug/pi")
def debug_pi(_: dict = Depends(admin_dep)):
    nodes = rows("SELECT * FROM pi_nodes ORDER BY last_seen DESC")
    cmds = rows("SELECT * FROM unlock_commands ORDER BY id DESC LIMIT 50")
    return {"pi_nodes": nodes, "unlock_commands": cmds}


@app.get("/api/v1/admin/nodes")
def admin_nodes(_: dict = Depends(admin_dep)):
    """超管设备监控：各 Pi 的局域网 IP/主机名/网卡/运行时长、在线判定与上线/IP 变更留痕。"""
    import json
    now = datetime.now()
    nodes = []
    for r in rows("SELECT * FROM pi_nodes ORDER BY last_seen DESC"):
        try:
            seen = datetime.strptime(str(r["last_seen"])[:19], "%Y-%m-%d %H:%M:%S")
            ago = max(0, int((now - seen).total_seconds()))
        except (ValueError, TypeError):
            ago = None
        r["online"] = ago is not None and ago <= NODE_ONLINE_SECONDS
        r["seconds_ago"] = ago
        try:
            r["nics"] = json.loads(r["nics"] or "[]")
        except (ValueError, TypeError):
            r["nics"] = []
        try:
            r["power"] = json.loads(r["power"] or "{}")
        except (ValueError, TypeError):
            r["power"] = {}
        r["power_flags"] = throttle_flags(r["power"].get("throttled", ""))
        nodes.append(r)
    return {"nodes": nodes,
            "node_events": rows("SELECT * FROM events WHERE type IN "
                                "('pi_online','pi_ip_change','pi_undervolt','pi_power_ok') "
                                "ORDER BY id DESC LIMIT 30"),
            "online_seconds": NODE_ONLINE_SECONDS}


@app.get("/api/v1/debug/events")
def debug_events(limit: int = 50, _: dict = Depends(admin_dep)):
    return {"events": rows("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)),
            "reminders": rows("SELECT r.*, i.name AS item_name FROM reminders r "
                              "LEFT JOIN items i ON i.id=r.item_id ORDER BY r.id DESC LIMIT 30")}


# ---------- 树莓派对接（共享密钥头 X-Pi-Secret）----------
def _pi_auth(x_pi_secret: Optional[str] = Header(None)):
    check_pi_secret(x_pi_secret, PI_SECRET)


# ---------- 触控屏扫码登录（一次性 ticket，小程序扫码确认）----------
LOGIN_TICKETS: dict[str, dict] = {}
LOGIN_PENDING_TTL = 300      # 出码后未扫码的有效期（秒）；扫码直达链接需要留出登录/注册时间
LOGIN_SESSION_TTL = 600      # 确认后屏幕会话有效期（秒）


def _ticket_user(ticket: str) -> Optional[dict]:
    t = LOGIN_TICKETS.get(ticket or "")
    if not t or t["status"] != "confirmed" or not t["user"]:
        return None
    if time.time() - t["confirmed_at"] > LOGIN_SESSION_TTL:
        LOGIN_TICKETS.pop(ticket, None)
        return None
    return t["user"]


class KioskLoginStartReq(BaseModel):
    site_url: str = ""     # Pi 探测后指定的二维码站点地址；为空则沿用服务端配置


@app.post("/api/v1/kiosk/login/start")
def login_start(req: KioskLoginStartReq, request: Request, _: None = Depends(_pi_auth)):
    ticket = uuid.uuid4().hex
    now = time.time()
    for k in [k for k, v in LOGIN_TICKETS.items() if now - v["created"] > LOGIN_SESSION_TTL * 2]:
        LOGIN_TICKETS.pop(k, None)
    site = (req.site_url or "").strip().rstrip("/") or PUBLIC_SITE_URL or str(request.base_url).rstrip("/")
    if site and (not site.startswith(("http://", "https://")) or any(ch.isspace() for ch in site)):
        raise HTTPException(400, "site_url 必须是合法的 http(s) 地址")
    qr_text = f"{site}/kiosk-login.html?ticket={ticket}"
    LOGIN_TICKETS[ticket] = {"status": "pending", "user": None,
                             "created": now, "confirmed_at": 0.0,
                             "qr_text": qr_text}
    return {"ticket": ticket, "qr_text": qr_text,
            "expires_in": LOGIN_PENDING_TTL}


@app.get("/api/v1/kiosk/login/qr")
def login_qr(ticket: str):
    import io
    from fastapi.responses import Response
    from qrcode import QRCode
    if ticket not in LOGIN_TICKETS:
        raise HTTPException(404, "登录码不存在")
    q = QRCode(box_size=10, border=2)
    q.add_data(LOGIN_TICKETS[ticket].get("qr_text") or f"fridge-login:{ticket}")
    buf = io.BytesIO()
    q.make_image(fill_color="#101820", back_color="white").save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png")


class TicketReq(BaseModel):
    ticket: str


@app.post("/api/v1/kiosk/login/confirm")
def login_confirm(req: TicketReq, user: dict = Depends(me_dep)):
    t = LOGIN_TICKETS.get(req.ticket)
    if not t:
        raise HTTPException(400, "登录码无效，请在屏幕上重新获取")
    if t["status"] == "pending" and time.time() - t["created"] > LOGIN_PENDING_TTL:
        raise HTTPException(400, "登录码已过期，请在屏幕上重新获取")
    if t["status"] == "confirmed" and t["user"]["id"] != user["id"]:
        raise HTTPException(400, "该登录码已被他人使用")
    t.update(status="confirmed", confirmed_at=time.time(),
             user={"id": user["id"], "openid": user["openid"],
                   "name": user["name"], "room": user["room"],
                   "role": user["role"]})
    db.log_event("kiosk_login", user["openid"], f"{user['name']} 屏幕登录")
    return {"ok": True, "name": user["name"]}


@app.get("/api/v1/kiosk/login/status")
def login_status(ticket: str):
    t = LOGIN_TICKETS.get(ticket)
    if not t:
        return {"status": "expired"}
    now = time.time()
    if t["status"] == "pending" and now - t["created"] > LOGIN_PENDING_TTL:
        return {"status": "expired"}
    if t["status"] == "confirmed" and now - t["confirmed_at"] > LOGIN_SESSION_TTL:
        return {"status": "expired"}
    if t["status"] != "confirmed":
        return {"status": t["status"], "user": None}
    u = t["user"]
    role = u.get("role", "student")
    quota, per_class = 5, 8
    used = 0
    if u.get("id"):
        row = db.conn().execute("SELECT quota, quota_per_class FROM users WHERE id=?",
                                (u["id"],)).fetchone()
        if row:
            quota = int(row["quota"] or 5)
            per_class = int(row["quota_per_class"] or 8)
        used = db.conn().execute(
            "SELECT COUNT(*) FROM items WHERE user_id=? "
            "AND status IN ('active','awaiting_scan')", (u["id"],)).fetchone()[0]
    remaining = max(0, quota - used) if role == "student" else 5
    return {"status": "confirmed",
            "user": {"name": u["name"], "room": u["room"], "role": role,
                     "quota": quota, "quota_per_class": per_class,
                     "used_classes": used, "remaining_classes": remaining}}


@app.get("/api/v1/admin/export-rows")
def admin_export_rows(_: None = Depends(_pi_auth)):
    """一次性数据迁移：逐表导出行数据 JSON（SQLite/MySQL 通用，仅迁移通道开启时可用）。"""
    if not ALLOW_DB_TRANSFER:
        raise HTTPException(403, "迁移通道未开启")
    return {"tables": {t: rows(f"SELECT * FROM {t}") for t in db.TABLES}}


@app.post("/api/v1/admin/import-rows")
async def admin_import_rows(req: Request):
    """一次性数据迁移：清空目标库各表后按行导入（含原主键 id）。"""
    if not ALLOW_DB_TRANSFER:
        raise HTTPException(403, "迁移通道未开启")
    check_pi_secret(req.headers.get("X-Pi-Secret"), PI_SECRET)
    body = await req.json()
    tables = body.get("tables") or {}
    c = db.conn()
    counts = {}
    for t in db.TABLES:
        rs = tables.get(t) or []
        c.execute(f"DELETE FROM {t}")
        for r in rs:
            cols = list(r.keys())
            # 反引号包裹列名：key 等 MySQL 保留字需要，SQLite 也接受反引号
            col_sql = ",".join(f"`{k}`" for k in cols)
            c.execute(f"INSERT INTO {t}({col_sql}) VALUES({','.join('?' * len(cols))})",
                      tuple(r[k] for k in cols))
        counts[t] = len(rs)
    return {"ok": True, "counts": counts}


class KioskUnlockReq(BaseModel):
    code: str


class KioskItemReq(BaseModel):
    name: str
    category: str = "其他"
    quantity: int = 1
    fridge_id: str = "fridge-01"
    login_ticket: str = ""
    expire_at: str = ""        # 可选：直接指定存放至；留空按全局存放天数


@app.post("/api/v1/kiosk/items")
async def kiosk_create_item(req: KioskItemReq, _: None = Depends(_pi_auth)):
    """触控屏登记：只建待入库台账 + 打印标签，不开锁；
    贴好标签扫二维码/输 8 位编码后 confirm-store 才真正入库并开锁。"""
    user = _ticket_user(req.login_ticket)
    if not user:
        raise HTTPException(400, "请先在屏幕上扫码登录后再登记")
    role_row = db.conn().execute("SELECT role FROM users WHERE id=?", (user["id"],)).fetchone()
    role = role_row["role"] if role_row else "student"
    user["role"] = role
    if role == "student":
        _fix_building_by_fridge(user, req.fridge_id)
    fridge_id = _building_fridge(user, req.fridge_id) if role == "student" else req.fridge_id
    if role == "student" and fridge_locked(fridge_id):
        raise HTTPException(403, "本楼冰箱已暂停学生存入，请点「登记排队」")
    keep = req.expire_at or batch.keep_until(date.today(), storage_days())
    enforce_quantity(role, user["id"], req.quantity)
    if role in ("manager", "admin"):
        # 宿管/超管登记的多为无主物品：挂"未认领"名下，入库后直接进待认领区
        owner = ensure_unclaimed_user()
        d = await new_item(req.name, req.category, req.quantity, keep,
                           fridge_id, owner["id"], f"kiosk-mgr:{user['name']}",
                           status="awaiting_scan")
        d["owner_name"], d["room"] = owner["name"], owner["room"]
        d["will_be"] = "pending_claim"
    else:
        enforce_quota(user["id"], role)
        d = await new_item(req.name, req.category, req.quantity, keep,
                           fridge_id, user["id"], f"kiosk:{user['name']}",
                           status="awaiting_scan")
        d["owner_name"], d["room"] = user["name"], user["room"]
        d["will_be"] = "active"
    d["status"] = "awaiting_scan"
    db.log_event("kiosk_add", user["openid"],
                 f"{d['code']} {req.name} 编号{d['batch_no']} 待扫码入库")
    return d


class KioskBatchItem(BaseModel):
    name: str
    category: str = "其他"
    quantity: int = 1


class KioskBatchReq(BaseModel):
    items: list[KioskBatchItem]
    fridge_id: str = "fridge-01"
    login_ticket: str = ""
    group_id: str = ""
    expire_at: str = ""


@app.post("/api/v1/kiosk/items/batch")
async def kiosk_create_batch(req: KioskBatchReq, _: None = Depends(_pi_auth)):
    """触控屏一次登记多类物品：共享 group_id，扫本批任意一张标签整批入库、只开锁一次。"""
    user = _ticket_user(req.login_ticket)
    if not user:
        raise HTTPException(400, "请先在屏幕上扫码登录后再登记")
    if not req.items or len(req.items) > 5:
        raise HTTPException(400, "一次可登记 1~5 类物品")
    role_row = db.conn().execute("SELECT role FROM users WHERE id=?", (user["id"],)).fetchone()
    role = role_row["role"] if role_row else "student"
    user["role"] = role
    if role == "student":
        _fix_building_by_fridge(user, req.fridge_id)
    fridge_id = _building_fridge(user, req.fridge_id) if role == "student" else req.fridge_id
    if role == "student" and fridge_locked(fridge_id):
        raise HTTPException(403, "本楼冰箱已暂停学生存入，请点「登记排队」")
    for idx, it in enumerate(req.items, 1):
        if not it.name.strip():
            raise HTTPException(400, f"第 {idx} 类物品名称不能为空")
        enforce_quantity(role, user["id"], it.quantity)
    keep = (req.expire_at or batch.keep_until(date.today(), storage_days())).strip()
    try:
        keep = datetime.strptime(keep[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "存放至日期格式应为 YYYY-MM-DD")
    gid = (req.group_id or "").strip()[:32] or uuid.uuid4().hex[:12]
    if req.group_id:
        # 同批次重试：先作废旧待确认行，避免额度重复占用与重复待入库
        db.conn().execute("UPDATE items SET status='cancelled' "
                          "WHERE group_id=? AND status='awaiting_scan'", (gid,))
    if role in ("manager", "admin"):
        owner = ensure_unclaimed_user()
        actor = f"kiosk-mgr:{user['name']}"
        will_be = "pending_claim"
    else:
        owner = user
        actor = f"kiosk:{user['name']}"
        will_be = "active"
        enforce_quota(user["id"], role, add_classes=len(req.items))
    created_rows = []
    try:
        for it in req.items:
            cat = (it.category or "").strip() or "其他"
            d = await new_item(it.name, cat, it.quantity, keep, fridge_id,
                               owner["id"], actor, status="awaiting_scan",
                               group_id=gid, auto_print=False)
            d["category"] = cat
            created_rows.append(d)
    except Exception:
        for d in created_rows:
            db.conn().execute("UPDATE items SET status='cancelled' WHERE id=?",
                              (d["item_id"],))
        raise
    out_items = []
    for it, d in zip(req.items, created_rows):
        out_items.append({
            "item_id": d["item_id"], "code": d["code"], "name": it.name.strip(),
            "category": d["category"], "quantity": it.quantity,
            "stored_quantity": it.quantity, "total": it.quantity,
            "keep_until": d["keep_until"], "batch_no": d["batch_no"],
            "stored_at": d["stored_at"], "color": d["color"], "group_id": gid,
        })
    total_labels = sum(it.quantity for it in req.items)
    db.log_event("kiosk_add_batch", user["openid"],
                 f"group={gid} {len(out_items)} 类共 {total_labels} 件 编号{created_rows[0]['batch_no']} 待扫码入库")
    return {"ok": True, "status": "awaiting_scan", "group_id": gid,
            "items": out_items, "will_be": will_be,
            "owner_name": owner["name"], "room": owner["room"],
            "keep_until": keep, "batch_no": created_rows[0]["batch_no"],
            "stored_at": created_rows[0]["stored_at"], "print": "pi"}


@app.post("/api/v1/kiosk/items/{code}/confirm-store")
def kiosk_confirm_store(code: str, _: None = Depends(_pi_auth)):
    """贴好标签后扫码/输 8 位编码：5 分钟内有效，整批转正式入库并只下发一次开锁。"""
    c = db.conn()
    row = dict(c.execute("SELECT * FROM items WHERE code=?",
                         (code.strip().upper(),)).fetchone() or {})
    if not row:
        raise HTTPException(404, "标签编码不存在")
    gid = (row.get("group_id") or "").strip()
    if row["status"] in ("active", "pending_claim"):
        return {"ok": True, "already": True, "code": row["code"], "name": row["name"],
                "status": row["status"], "batch_no": row["batch_no"],
                "keep_until": row["expire_at"], "group_id": gid, "count": 0}
    if row["status"] != "awaiting_scan":
        raise HTTPException(400, "该标签已作废，请重新登记")
    if fridge_locked(row["fridge_id"]):
        owner = c.execute("SELECT role FROM users WHERE id=?",
                          (row["user_id"],)).fetchone()
        if row["user_id"] != ensure_unclaimed_user()["id"] and owner and owner["role"] == "student":
            raise HTTPException(403, "本楼冰箱已暂停学生存入，请先登记排队")
    try:
        created = datetime.strptime(str(row["created_at"])[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        created = datetime.now()
    if gid:
        group_rows = [dict(r) for r in c.execute(
            "SELECT * FROM items WHERE group_id=? AND status='awaiting_scan' ORDER BY id",
            (gid,)).fetchall()]
        if not any(g["id"] == row["id"] for g in group_rows):
            group_rows.insert(0, row)
    else:
        group_rows = [row]
    total_qty = sum(int(g.get("quantity") or 1) for g in group_rows)
    if datetime.now() - created > timedelta(
            seconds=await_scan_seconds(total_qty, len(group_rows))):
        ids = [g["id"] for g in group_rows]
        c.execute(f"UPDATE items SET status='cancelled' "
                  f"WHERE id IN ({','.join('?' * len(ids))})", ids)
        raise HTTPException(400, "登记已超时作废，请重新登记")
    un = ensure_unclaimed_user()
    for g in group_rows:
        st = "pending_claim" if g["user_id"] == un["id"] else "active"
        c.execute("UPDATE items SET status=? WHERE id=?", (st, g["id"]))
    final = "pending_claim" if row["user_id"] == un["id"] else "active"
    ts = int(time.time())
    token = sign_unlock(row["code"], ts, PI_SECRET)
    c.execute(
        "INSERT INTO unlock_commands(item_id,fridge_id,code,ts,token,actor) VALUES(?,?,?,?,?,?)",
        (row["id"], row["fridge_id"], row["code"], ts, token, "kiosk"))
    # 完成排队闭环：本人有在排的，存入成功后置 fulfilled
    q = c.execute(
        "SELECT id FROM queue WHERE user_id=? AND fridge_id=? "
        "AND status IN ('waiting','notified') ORDER BY id LIMIT 1",
        (row["user_id"], row["fridge_id"])).fetchone()
    if q:
        c.execute("UPDATE queue SET status='fulfilled', fulfilled_item_id=? WHERE id=?",
                  (row["id"], q["id"]))
    db.log_event("kiosk_confirm_store", "kiosk",
                 f"{row['code']} {row['name']} 编号{row['batch_no']} 扫码入库并开锁"
                 + (f"（同批 {len(group_rows)} 类）" if len(group_rows) > 1 else ""))
    return {"ok": True, "code": row["code"], "name": row["name"], "status": final,
            "batch_no": row["batch_no"], "keep_until": row["expire_at"],
            "group_id": gid, "count": len(group_rows),
            "group": [{"code": g["code"], "name": g["name"],
                       "quantity": g["quantity"]} for g in group_rows]}


@app.post("/api/v1/kiosk/items/{code}/cancel-store")
def kiosk_cancel_store(code: str, _: None = Depends(_pi_auth)):
    """触控屏 60 秒未扫到标签：即时作废本批待入库登记（门从未开过，物品没进箱）。
    已入库/已作废的编码不动，返回当前状态。"""
    c = db.conn()
    row = dict(c.execute("SELECT * FROM items WHERE code=?",
                         (code.strip().upper(),)).fetchone() or {})
    if not row:
        raise HTTPException(404, "标签编码不存在")
    gid = (row.get("group_id") or "").strip()
    if row["status"] != "awaiting_scan":
        return {"ok": True, "already": True, "code": row["code"],
                "status": row["status"], "group_id": gid, "count": 0}
    if gid:
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM items WHERE group_id=? AND status='awaiting_scan'",
            (gid,)).fetchall()]
        if row["id"] not in ids:
            ids.append(row["id"])
    else:
        ids = [row["id"]]
    for i in ids:
        c.execute("UPDATE items SET status='cancelled' WHERE id=?", (i,))
    db.log_event("kiosk_cancel_store", "kiosk",
                 f"{row['code']} {row['name']} 编号{row['batch_no']} 扫码超时作废"
                 + (f"（同批 {len(ids)} 类）" if len(ids) > 1 else ""))
    return {"ok": True, "code": row["code"], "status": "cancelled",
            "group_id": gid, "count": len(ids)}


class TakeoutDoneReq(BaseModel):
    code: str
    taken: bool
    take_qty: int = 1                 # 默认取 1 件；0 表示全部取走
    take_token: str = ""              # 同一开锁指令重复确认不重复扣件


@app.post("/api/v1/kiosk/takeout-done")
def kiosk_takeout_done(req: TakeoutDoneReq, _: None = Depends(_pi_auth)):
    """触控屏取出确认：默认取 1 件；take_qty=0 全部取走；false 继续存放不扣件。"""
    c = db.conn()
    row = c.execute("SELECT * FROM items WHERE code=?", (req.code.strip(),)).fetchone()
    if not row:
        raise HTTPException(404, "标签编码不存在")
    if row["status"] not in ("active", "pending_claim"):
        return {"ok": True, "status": row["status"], "already": True}
    if req.taken:
        return take_from_item(c, row, "kiosk", req.take_qty or 0,
                              "all" if req.take_qty == 0 else "one", req.take_token)
    db.log_event("kiosk_keep_storing", "kiosk", f"{row['code']} {row['name']} 继续存放")
    return {"ok": True, "status": row["status"], "quantity": row["quantity"],
            "stored_quantity": row["stored_quantity"], "taken_qty": 0}


@app.get("/api/v1/kiosk/my-items")
def kiosk_my_items(login_ticket: str):
    """屏幕取出屏的「我的物品」列表（凭已确认的登录 ticket）。"""
    user = _ticket_user(login_ticket)
    if not user:
        raise HTTPException(401, "登录已失效，请重新扫码")
    items = rows("SELECT * FROM items WHERE user_id=? AND status='active'", (user["id"],))
    return {"items": volume.attach(colors.decorate(items, WARN_DAYS)), "user": user}


@app.get("/api/v1/admin/storage-probe")
def storage_probe(_: None = Depends(_pi_auth)):
    """诊断：/app/data 是否独立挂载（比较设备号 + 读 mounts）。"""
    import os
    data_st = os.stat(db.DATA_DIR)
    root_st = os.stat("/")
    mounts = [l for l in open("/proc/mounts").read().splitlines()
              if "data" in l or "nfs" in l or "cpfs" in l or "cfs" in l]
    return {"data_dir": str(db.DATA_DIR), "same_device_as_root": data_st.st_dev == root_st.st_dev,
            "db_exists": db.DB_PATH.exists(), "mounts": mounts[:6]}


@app.post("/api/v1/kiosk/unlock")
def kiosk_unlock(req: KioskUnlockReq, _: None = Depends(_pi_auth)):
    """触控屏取出：本机设备即 trusted（面前有人输码/扫标签），复用一次性令牌轮询链路。"""
    row = db.conn().execute("SELECT * FROM items WHERE code=?", (req.code.strip(),)).fetchone()
    if not row:
        raise HTTPException(404, "标签编码不存在")
    if row["status"] == "awaiting_scan":
        raise HTTPException(400, "这件物品还没完成入库：请先扫描或输入刚打印的标签编码")
    if row["status"] not in ("active", "pending_claim"):
        raise HTTPException(400, "物品不在库（已取出登记或已清理）")
    ts = int(time.time())
    token = sign_unlock(row["code"], ts, PI_SECRET)
    db.conn().execute(
        "INSERT INTO unlock_commands(item_id,fridge_id,code,ts,token,actor) VALUES(?,?,?,?,?,?)",
        (row["id"], row["fridge_id"], row["code"], ts, token, "kiosk"))
    db.log_event("kiosk_unlock", "kiosk",
                 f"{row['code']} {row['name']}" + ("（待认领）" if row["status"] == "pending_claim" else ""))
    return {"ok": True, "code": row["code"], "name": row["name"],
            "status": row["status"], "quantity": row["quantity"],
            "stored_quantity": row["stored_quantity"]}


# ---------- 触控屏：满柜排队 / 呼叫宿管 / 状态 ----------
def _resolve_fridge(fridge_id: str = "", building: str = "") -> str:
    if fridge_id:
        return fridge_id.strip()
    if building:
        row = db.conn().execute("SELECT fridge_id FROM buildings WHERE name=?",
                                (building.strip(),)).fetchone()
        if not row:
            raise HTTPException(404, "楼宇不存在")
        return row["fridge_id"]
    return "fridge-01"


def _queue_position(fridge_id: str, qid: int) -> int:
    return db.conn().execute(
        "SELECT COUNT(*) FROM queue WHERE fridge_id=? AND status IN ('waiting','notified') "
        "AND id<=?", (fridge_id, qid)).fetchone()[0]


async def notify_queue(fridge_id: str, actor: str = "system", renotify: bool = False) -> int:
    """通知排队学生冰箱已空出；手动补发时对已通知的做 1 小时冷却。"""
    qs = rows("SELECT q.*, u.email, u.email_verified, u.name AS owner_name "
              "FROM queue q JOIN users u ON u.id=q.user_id "
              "WHERE q.fridge_id=? AND q.status IN ('waiting','notified') ORDER BY q.id",
              (fridge_id,))
    now = datetime.now()
    sent = 0
    for q in qs:
        if q["status"] == "notified":
            if not renotify:
                continue
            try:
                last = datetime.strptime(str(q["notified_at"])[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                last = None
            if last and now - last < timedelta(hours=1):
                continue
        pos = _queue_position(fridge_id, q["id"])
        body = (f"{q.get('owner_name') or '同学'}，你排队的冰箱已空出，当前第 {pos} 位。\n"
                f"登记的物品「{q['item_name']}」请尽快到冰箱触控屏取号完成存入。")
        ok, msg = await _mail_user(q, "寝室冰箱 - 冰箱已空出，请尽快存入", body)
        _log_reminder(None, q["user_id"], "queue", ok, f"queue#{q['id']} pos={pos} {msg}")
        db.conn().execute(
            "UPDATE queue SET status='notified', notified_at=datetime('now','localtime') "
            "WHERE id=?", (q["id"],))
        sent += 1
    if sent:
        db.log_event("queue_notify", actor, f"{fridge_id} 通知 {sent} 人")
    return sent


@app.get("/api/v1/kiosk/state")
def kiosk_state(fridge_id: str = "fridge-01", _: None = Depends(_pi_auth)):
    """触控屏：当前是否上锁、存放天数、当天批次编号。"""
    return {"fridge_id": fridge_id, "locked": fridge_locked(fridge_id),
            "storage_days": storage_days(), "batch_no": batch.batch_no(date.today()),
            "today": date.today().isoformat()}


class KioskQueueReq(BaseModel):
    login_ticket: str = ""
    name: str
    category: str = "其他"
    quantity: int = 1
    fridge_id: str = "fridge-01"


@app.post("/api/v1/kiosk/queue")
def kiosk_queue_join(req: KioskQueueReq, _: None = Depends(_pi_auth)):
    """满柜排队登记：不建台账、不打印标签、不开锁。"""
    user = _ticket_user(req.login_ticket)
    if not user:
        raise HTTPException(400, "请先在屏幕上扫码登录")
    if not fridge_locked(req.fridge_id):
        raise HTTPException(400, "冰箱现在可以正常存入，请直接登记")
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "请填写物品名称")
    c = db.conn()
    row = c.execute("SELECT * FROM queue WHERE user_id=? AND fridge_id=? "
                    "AND status IN ('waiting','notified') ORDER BY id LIMIT 1",
                    (user["id"], req.fridge_id)).fetchone()
    if row:
        c.execute("UPDATE queue SET item_name=?, category=?, quantity=? WHERE id=?",
                  (name, req.category, max(1, req.quantity), row["id"]))
        qid, updated = row["id"], True
    else:
        cur = c.execute("INSERT INTO queue(fridge_id,user_id,item_name,category,quantity) "
                        "VALUES(?,?,?,?,?)",
                        (req.fridge_id, user["id"], name, req.category,
                         max(1, req.quantity)))
        qid, updated = cur.lastrowid, False
    pos = _queue_position(req.fridge_id, qid)
    db.log_event("queue_join", user["openid"], f"{name} 第{pos}位")
    return {"ok": True, "id": qid, "position": pos, "updated": updated}


@app.get("/api/v1/kiosk/my-queue")
def kiosk_my_queue(login_ticket: str, fridge_id: str = "fridge-01"):
    user = _ticket_user(login_ticket)
    if not user:
        raise HTTPException(401, "登录已失效，请重新扫码")
    row = db.conn().execute("SELECT * FROM queue WHERE user_id=? AND fridge_id=? "
                            "AND status IN ('waiting','notified') ORDER BY id LIMIT 1",
                            (user["id"], fridge_id)).fetchone()
    if not row:
        return {"queue": None, "locked": fridge_locked(fridge_id)}
    q = dict(row)
    q["position"] = _queue_position(fridge_id, q["id"])
    return {"queue": q, "locked": fridge_locked(fridge_id)}


class QueueCancelReq(BaseModel):
    login_ticket: str = ""
    id: int = 0


@app.post("/api/v1/kiosk/queue/cancel")
def kiosk_queue_cancel(req: QueueCancelReq, _: None = Depends(_pi_auth)):
    user = _ticket_user(req.login_ticket)
    if not user:
        raise HTTPException(401, "登录已失效，请重新扫码")
    row = db.conn().execute("SELECT * FROM queue WHERE user_id=? AND status IN "
                            "('waiting','notified') ORDER BY id LIMIT 1",
                            (user["id"],)).fetchone()
    if not row:
        return {"ok": True, "cancelled": False}
    db.conn().execute("UPDATE queue SET status='cancelled' WHERE id=?", (row["id"],))
    db.log_event("queue_cancel", user["openid"], f"{row['item_name']}")
    return {"ok": True, "cancelled": True}


class CallReq(BaseModel):
    fridge_id: str = "fridge-01"
    kind: str                  # unlock | full | supply
    note: str = ""


CALL_KINDS = ("unlock", "full", "supply")


@app.post("/api/v1/kiosk/call")
def kiosk_call(req: CallReq, _: None = Depends(_pi_auth)):
    """匿名呼叫宿管：不记录 openid/姓名，只留冰箱与种类。"""
    if req.kind not in CALL_KINDS:
        raise HTTPException(400, "未知呼叫类型")
    cutoff = (datetime.now() - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    dup = db.conn().execute(
        "SELECT id FROM calls WHERE fridge_id=? AND kind=? AND status='open' "
        "AND created_at >= ?", (req.fridge_id, req.kind, cutoff)).fetchone()
    if dup:
        return {"ok": True, "deduped": True}
    db.conn().execute("INSERT INTO calls(fridge_id,kind,note) VALUES(?,?,?)",
                      (req.fridge_id, req.kind, req.note.strip()[:255]))
    db.log_event("call", "kiosk", f"{req.fridge_id} {req.kind}")
    return {"ok": True, "deduped": False}


# ---------- 宿管：上锁 / 排队清单 / 呼叫 / 清理提醒 / 存放天数 ----------
class FridgeLockReq(BaseModel):
    locked: bool
    fridge_id: str = ""
    building: str = ""


@app.post("/api/v1/fridge/lock")
async def set_fridge_lock(req: FridgeLockReq, user: dict = Depends(manager_dep)):
    """暂停学生存入：宿管代存、取出和继续存放不受影响；恢复时通知排队学生。"""
    fridge = _resolve_fridge(req.fridge_id, req.building)
    db.set_setting(f"fridge_locked:{fridge}", "1" if req.locked else "0")
    db.log_event("fridge_lock", user["openid"],
                 f"{fridge} -> {'暂停学生存入' if req.locked else '恢复学生存入'}")
    notified = 0
    if not req.locked:
        notified = await notify_queue(fridge, user["openid"])
    return {"ok": True, "fridge_id": fridge, "locked": req.locked, "notified": notified}


@app.get("/api/v1/fridge/state")
def fridge_state(building: str = "", fridge_id: str = "",
                 _: dict = Depends(manager_dep)):
    fridge = _resolve_fridge(fridge_id, building)
    queued = db.conn().execute(
        "SELECT COUNT(*) FROM queue WHERE fridge_id=? AND status IN ('waiting','notified')",
        (fridge,)).fetchone()[0]
    calls = db.conn().execute(
        "SELECT COUNT(*) FROM calls WHERE fridge_id=? AND status='open'",
        (fridge,)).fetchone()[0]
    return {"fridge_id": fridge, "locked": fridge_locked(fridge),
            "queue_count": queued, "open_calls": calls,
            "storage_days": storage_days()}


@app.get("/api/v1/queue")
def list_queue(status: str = "open", building: str = "",
               _: dict = Depends(manager_dep)):
    where, args = "1=1", []
    if status == "open":
        where += " AND q.status IN ('waiting','notified')"
    elif status and status != "all":
        where += " AND q.status=?"
        args.append(status)
    if building:
        where += " AND q.fridge_id IN (SELECT fridge_id FROM buildings WHERE name=?)"
        args.append(building)
    qs = rows("SELECT q.*, u.name AS user_name, u.room, b.name AS building "
              "FROM queue q JOIN users u ON u.id=q.user_id "
              "LEFT JOIN buildings b ON b.fridge_id=q.fridge_id "
              f"WHERE {where} ORDER BY q.id", args)
    for q in qs:
        q["position"] = _queue_position(q["fridge_id"], q["id"])
    return {"queue": qs}


@app.get("/api/v1/queue/mine")
def my_queue(user: dict = Depends(me_dep)):
    """学生查看自己在排队中的登记（满柜后扫码登记的那条）。"""
    fridge = _building_fridge(user, "fridge-01")
    row = db.conn().execute(
        "SELECT * FROM queue WHERE user_id=? AND fridge_id=? "
        "AND status IN ('waiting','notified') ORDER BY id LIMIT 1",
        (user["id"], fridge)).fetchone()
    if not row:
        return {"queue": None, "locked": fridge_locked(fridge)}
    q = dict(row)
    q["position"] = _queue_position(fridge, q["id"])
    return {"queue": q, "locked": fridge_locked(fridge)}


@app.post("/api/v1/queue/mine/cancel")
def cancel_my_queue(user: dict = Depends(me_dep)):
    fridge = _building_fridge(user, "fridge-01")
    row = db.conn().execute(
        "SELECT id, item_name FROM queue WHERE user_id=? AND fridge_id=? "
        "AND status IN ('waiting','notified') ORDER BY id LIMIT 1",
        (user["id"], fridge)).fetchone()
    if not row:
        return {"ok": True, "cancelled": False}
    db.conn().execute("UPDATE queue SET status='cancelled' WHERE id=?", (row["id"],))
    db.log_event("queue_cancel", user["openid"], row["item_name"])
    return {"ok": True, "cancelled": True}


class QueueNotifyReq(BaseModel):
    fridge_id: str = ""
    building: str = ""


@app.post("/api/v1/queue/notify")
async def queue_notify(req: QueueNotifyReq, user: dict = Depends(manager_dep)):
    fridge = _resolve_fridge(req.fridge_id, req.building)
    n = await notify_queue(fridge, user["openid"], renotify=True)
    return {"ok": True, "sent": n, "fridge_id": fridge}


@app.get("/api/v1/calls")
def list_calls(status: str = "open", building: str = "",
               _: dict = Depends(manager_dep)):
    where, args = "1=1", []
    if status and status != "all":
        where += " AND c.status=?"
        args.append(status)
    if building:
        where += " AND c.fridge_id IN (SELECT fridge_id FROM buildings WHERE name=?)"
        args.append(building)
    cs = rows("SELECT c.*, b.name AS building FROM calls c "
              "LEFT JOIN buildings b ON b.fridge_id=c.fridge_id "
              f"WHERE {where} ORDER BY c.id DESC LIMIT 100", args)
    labels = {"unlock": "申请开锁", "full": "冰箱已满", "supply": "缺少耗材"}
    for c in cs:
        c["kind_label"] = labels.get(c["kind"], c["kind"])
    open_n = db.conn().execute("SELECT COUNT(*) FROM calls WHERE status='open'").fetchone()[0]
    return {"calls": cs, "open_count": open_n}


@app.post("/api/v1/calls/{call_id}/done")
def call_done(call_id: int, user: dict = Depends(manager_dep)):
    row = db.conn().execute("SELECT id FROM calls WHERE id=?", (call_id,)).fetchone()
    if not row:
        raise HTTPException(404, "呼叫不存在")
    db.conn().execute(
        "UPDATE calls SET status='done', handled_at=datetime('now','localtime'), "
        "handled_by=? WHERE id=?", (user["openid"], call_id))
    db.log_event("call_done", user["openid"], f"call#{call_id}")
    return {"ok": True}


class StorageDaysReq(BaseModel):
    days: int


@app.get("/api/v1/settings/storage-days")
def get_storage_days(_: dict = Depends(manager_dep)):
    return {"days": storage_days()}


@app.post("/api/v1/settings/storage-days")
def set_storage_days(req: StorageDaysReq, admin: dict = Depends(admin_dep)):
    if not (1 <= req.days <= 60):
        raise HTTPException(400, "存放天数需在 1~60 天之间")
    db.set_setting("storage_days", req.days)
    db.log_event("storage_days_set", admin["openid"], f"{req.days} 天")
    return {"ok": True, "days": req.days}


class KeepUntilReq(BaseModel):
    keep_until: str


@app.post("/api/v1/items/{item_id}/keep-until")
def set_keep_until(item_id: int, req: KeepUntilReq, admin: dict = Depends(admin_dep)):
    """单件物品改存放至（仅超管）。"""
    try:
        keep = datetime.strptime(req.keep_until[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "存放至格式应为 YYYY-MM-DD")
    row = db.conn().execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "物品不存在")
    db.conn().execute("UPDATE items SET expire_at=?, escalated=0 WHERE id=?",
                      (keep, item_id))
    db.log_event("keep_until_edit", admin["openid"],
                 f"{row['code']} {row['name']} {row['expire_at']} -> {keep}")
    return {"ok": True, "keep_until": keep}


async def _mail_cleaned(row) -> tuple[bool, str]:
    """给物品主人发「已被清理」邮件。无主物品不改状态，只返回原因。"""
    if row["user_id"] == ensure_unclaimed_user()["id"]:
        return False, "无主物品，没有可提醒的学生"
    body = (f"{row['owner_name'] or '同学'}，你的物品「{row['name']}」"
            f"（编码 {row['code']}）已于 {date.today().isoformat()} 被宿管清理。\n"
            f"如有疑问请到宿管处确认。")
    ok, msg = await _mail_user(
        {"email": row["owner_email"], "email_verified": row["owner_email_verified"]},
        f"寝室冰箱 - 「{row['name']}」已被清理", body)
    _log_reminder(row["id"], row["user_id"], "cleaned", ok, msg)
    return ok, msg


@app.post("/api/v1/items/{item_id}/notify-cleaned")
async def notify_cleaned(item_id: int, user: dict = Depends(manager_dep)):
    """宿管清理后的通知：告诉学生物品已被清理，请到宿管处确认。"""
    row = db.conn().execute(
        "SELECT i.*, u.openid AS owner_openid, u.name AS owner_name, "
        "u.email AS owner_email, u.email_verified AS owner_email_verified "
        "FROM items i JOIN users u ON u.id=i.user_id WHERE i.id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "物品不存在")
    if row["user_id"] == ensure_unclaimed_user()["id"]:
        raise HTTPException(400, "无主物品，没有可提醒的学生")
    if row["status"] not in ("removed", "taken_out"):
        raise HTTPException(400, "请先完成清理留痕，再提醒学生")
    ok, msg = await _mail_cleaned(row)
    db.log_event("cleaned_notify", user["openid"], f"{row['code']} {row['name']}")
    return {"ok": ok, "msg": msg}


class OfflineItem(BaseModel):
    code: str
    name: str
    category: str = "其他"
    keep_until: str = ""
    expire_at: str = ""        # 兼容旧版离线队列
    quantity: int = 1
    group_id: str = ""
    fridge_id: str = "fridge-01"
    stored_at: str = ""
    batch_no: int | None = None


class OfflineItemsReq(BaseModel):
    items: list[OfflineItem]


@app.post("/api/v1/pi/offline-items")
def pi_offline_items(req: OfflineItemsReq, _: None = Depends(_pi_auth)):
    """断网期间在派本机登记的物品：联网后按标签编码幂等补录进待认领区。"""
    c = db.conn()
    owner = ensure_unclaimed_user()
    created, skipped, invalid = [], [], []
    for it in req.items:
        code = it.code.strip().upper()
        if not (4 <= len(code) <= 32) or not code.isalnum() or not it.name.strip():
            invalid.append(it.code)
            continue
        keep_src = it.keep_until or it.expire_at
        try:
            keep = (datetime.strptime(keep_src[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
                    if keep_src else batch.keep_until(it.stored_at or date.today(),
                                                      storage_days()))
        except ValueError:
            invalid.append(code)
            continue
        stored = (it.stored_at or date.today().isoformat())[:10]
        try:
            datetime.strptime(stored, "%Y-%m-%d")
        except ValueError:
            invalid.append(code)
            continue
        if c.execute("SELECT id FROM items WHERE code=?", (code,)).fetchone():
            skipped.append(code)
            continue
        qty = max(1, it.quantity)
        c.execute("INSERT INTO items(code,user_id,fridge_id,name,category,quantity,"
                  "stored_quantity,group_id,expire_at,status,stored_at,batch_no) "
                  "VALUES(?,?,?,?,?,?,?,?,?,'pending_claim',?,?)",
                  (code, owner["id"], it.fridge_id, it.name.strip(), it.category,
                   qty, qty, (it.group_id or "").strip()[:32], keep, stored,
                   batch.batch_no(stored)))
        created.append(code)
        db.log_event("offline_item_sync", "kiosk",
                     f"{code} {it.name} 断网登记补录进待认领区")
    return {"ok": True, "created": created, "skipped": skipped, "invalid": invalid}


@app.get("/api/v1/pi/pending-unlocks")
def pending_unlocks(fridge_id: str, _: None = Depends(_pi_auth)):
    c = db.conn()
    now = int(time.time())
    # 超时未被领取/未回执的指令置为 expired
    c.execute("UPDATE unlock_commands SET status='expired' "
              "WHERE status='pending' AND ts < ?", (now - UNLOCK_TTL,))
    c.execute("UPDATE unlock_commands SET status='expired' "
              "WHERE status='dispatched' AND ts < ?", (now - UNLOCK_TTL,))
    pend = rows("SELECT * FROM unlock_commands WHERE fridge_id=? AND status='pending' "
                "ORDER BY id", (fridge_id,))
    ids = [p["id"] for p in pend]
    if ids:
        c.execute(f"UPDATE unlock_commands SET status='dispatched' "
                  f"WHERE id IN ({','.join('?' * len(ids))})", ids)
    return {"commands": [{"code": p["code"], "ts": p["ts"], "token": p["token"]} for p in pend]}


class UnlockResult(BaseModel):
    code: str
    status: str                 # unlocked | rejected
    reason: str = ""


@app.post("/api/v1/pi/unlock-result")
def unlock_result(req: UnlockResult, _: None = Depends(_pi_auth)):
    st = "unlocked" if req.status == "unlocked" else "rejected"
    db.conn().execute("UPDATE unlock_commands SET status=?, result_reason=?, "
                      "acked_at=datetime('now','localtime') WHERE code=?",
                      (st, req.reason, req.code))
    db.log_event("unlock_ack", req.code, f"{st} {req.reason}")
    return {"ok": True}


class Heartbeat(BaseModel):
    fridge_id: str
    is_locked: bool = True
    mock: bool = False
    version: str = ""
    extra: dict = {}
    ip: str = ""
    hostname: str = ""
    uptime_s: int = 0
    nics: list = []
    boot_id: str = ""
    power: dict = {}


# get_throttled 位含义（低 4 位=当前状态，bit16~19=自开机以来发生过）
THROTTLE_BITS = ((0, "当前欠压"), (1, "当前限频"), (2, "当前节流"), (3, "当前软温限"),
                 (16, "曾欠压"), (17, "曾限频"), (18, "曾节流"), (19, "曾软温限"))


def throttle_flags(throttled: str) -> list:
    try:
        v = int(str(throttled), 16)
    except (TypeError, ValueError):
        return []
    return [label for bit, label in THROTTLE_BITS if v & (1 << bit)]


@app.post("/api/v1/pi/heartbeat")
def heartbeat(req: Heartbeat, _: None = Depends(_pi_auth)):
    import json
    old = db.conn().execute("SELECT ip, boot_id, power FROM pi_nodes WHERE fridge_id=?",
                            (req.fridge_id,)).fetchone()
    if old is None or (req.boot_id and old["boot_id"] != req.boot_id):
        db.log_event("pi_online", req.fridge_id,
                     f"ip={req.ip or '-'} host={req.hostname or '-'}")
    elif req.ip and old["ip"] and old["ip"] != req.ip:
        db.log_event("pi_ip_change", req.fridge_id, f"{old['ip']} -> {req.ip}")
    new_flags = throttle_flags(req.power.get("throttled", ""))
    old_flags = []
    if old is not None:
        try:
            old_flags = throttle_flags(json.loads(old["power"] or "{}").get("throttled", ""))
        except (ValueError, TypeError):
            pass
    if "当前欠压" in new_flags and "当前欠压" not in old_flags:
        db.log_event("pi_undervolt", req.fridge_id,
                     f"输入 {req.power.get('v')}V throttled={req.power.get('throttled')}")
    elif "当前欠压" in old_flags and "当前欠压" not in new_flags:
        db.log_event("pi_power_ok", req.fridge_id,
                     f"欠压恢复 throttled={req.power.get('throttled')}")
    db.conn().execute(
        "INSERT INTO pi_nodes(fridge_id,is_locked,mock,version,payload,last_seen,"
        "ip,hostname,uptime_s,nics,boot_id,power) "
        "VALUES(?,?,?,?,?,datetime('now','localtime'),?,?,?,?,?,?) "
        "ON CONFLICT(fridge_id) DO UPDATE SET is_locked=excluded.is_locked, "
        "mock=excluded.mock, version=excluded.version, payload=excluded.payload, "
        "last_seen=excluded.last_seen, ip=excluded.ip, hostname=excluded.hostname, "
        "uptime_s=excluded.uptime_s, nics=excluded.nics, boot_id=excluded.boot_id, "
        "power=excluded.power",
        (req.fridge_id, int(req.is_locked), int(req.mock), req.version,
         json.dumps(req.extra, ensure_ascii=False), req.ip, req.hostname,
         req.uptime_s, json.dumps(req.nics, ensure_ascii=False), req.boot_id,
         json.dumps(req.power, ensure_ascii=False)))
    return {"ok": True}


@app.get("/api/v1/export/items.csv")
def export_items_csv(status: str = "all", building: str = "",
                     user: dict = Depends(manager_dep)):
    """台账导出（Excel 可直接打开）。status=all|active|pending_claim|archived。"""
    import csv as _csv
    import io
    sql = ("SELECT i.*, u.name AS owner_name, u.room AS owner_room, u.building AS owner_building "
           "FROM items i JOIN users u ON u.id=i.user_id WHERE 1=1")
    args: list = []
    if building:
        sql += " AND i.fridge_id IN (SELECT fridge_id FROM buildings WHERE name=?)"
        args.append(building)
    if status == "active":
        sql += " AND i.status='active'"
    elif status == "pending_claim":
        sql += " AND i.status='pending_claim'"
    elif status == "archived":
        sql += " AND i.status IN ('taken_out','removed')"
    sql += " ORDER BY i.id"
    st_label = {"active": "在库", "pending_claim": "待认领",
                "taken_out": "已取出", "removed": "已清理"}
    items = volume.attach(colors.decorate(rows(sql, args), WARN_DAYS))
    buf = io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["编码", "编号", "物品名", "类别", "存入件数", "剩余件数", "主人", "寝室", "楼宇", "冰箱",
                "存放日期", "存放至", "状态", "紧急度", "估算体积(L)", "登记时间"])
    for it in items:
        w.writerow([it["code"], it.get("batch_no") or "", it["name"], it["category"],
                    it.get("stored_quantity") or it["quantity"], it["quantity"],
                    it["owner_name"], it["owner_room"], it.get("owner_building") or "未分楼",
                    it["fridge_id"], it.get("stored_at") or it["created_at"][:10],
                    it["expire_at"], st_label.get(it["status"], it["status"]),
                    it.get("color_label", ""), round((it.get("vol_est_ml") or 0) / 1000, 1),
                    it["created_at"]])
    db.log_event("export_csv", user["openid"], f"status={status} building={building or '全部'}")
    return Response(content="\ufeff" + buf.getvalue(),
                    media_type="text/csv; charset=utf-8")


@app.get("/api/v1/notifications/mine")
def my_notifications(user: dict = Depends(me_dep)):
    """订阅兜底：微信推送历史（含未送达原因），学生页可直接查看，不依赖订阅额度。"""
    rs = rows("SELECT r.created_at, r.status, r.channel, r.detail, "
              "i.name AS item_name, i.expire_at "
              "FROM reminders r LEFT JOIN items i ON i.id=r.item_id "
              "WHERE r.user_id=? ORDER BY r.id DESC LIMIT 20", (user["id"],))
    return {"notifications": rs}


@app.get("/api/v1/unlock_logs")
def unlock_logs(limit: int = Query(50), _: dict = Depends(manager_dep)):
    """开锁记录：谁在何时开了哪个物品（小程序发起带操作人，屏幕发起标"屏幕"）。"""
    limit = max(1, min(200, limit))
    rs = rows("SELECT uc.id, uc.code, uc.fridge_id, uc.status, uc.result_reason, "
              "uc.created_at, uc.acked_at, uc.actor, "
              "i.name AS item_name, u.name AS owner_name, u.room AS owner_room, "
              "au.name AS actor_name, au.room AS actor_room "
              "FROM unlock_commands uc "
              "LEFT JOIN items i ON i.id=uc.item_id "
              "LEFT JOIN users u ON u.id=i.user_id "
              "LEFT JOIN users au ON au.openid=uc.actor "
              "ORDER BY uc.id DESC LIMIT ?", (limit,))
    for r in rs:
        if not r["actor_name"]:
            r["actor_name"] = "屏幕输码/扫码" if r["actor"] == "kiosk" else (r["actor"] or "屏幕输码/扫码")
    return {"logs": rs}


@app.get("/api/v1/admin/backup-rows")
def admin_backup_rows(_: None = Depends(_pi_auth)):
    """每日冷备通道：仅 X-Pi-Secret 鉴权（不受迁移开关限制），供树莓派 cron 拉取存档。"""
    return {"ts": int(time.time()),
            "tables": {t: rows(f"SELECT * FROM {t}") for t in db.TABLES}}


@app.get("/healthz")
def healthz():
    return {"ok": True, "build": build_tag(),
            "backend": "mysql" if db.USING_MYSQL else "sqlite"}


@app.get("/api/v1/admin/env-probe")
def env_probe(x_pi_secret: Optional[str] = Header(None)):
    """临时诊断：确认云托管出口代理/CA 环境（仅 Pi 密钥可用）。"""
    check_pi_secret(x_pi_secret, PI_SECRET)
    import ssl
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy",
            "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
    return {"env": {k: os.environ.get(k) for k in keys if os.environ.get(k)},
            "default_ca_paths": ssl.get_default_verify_paths()._asdict()}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=CFG["server"]["host"], port=CFG["server"]["port"])
