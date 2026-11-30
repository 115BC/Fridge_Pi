"""超管账号管理、邮箱例外与暂停学生存入的回归测试（不需要起服务）。"""
import asyncio
import inspect
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["FRIDGE_DATA_DIR"] = tempfile.mkdtemp(prefix="fridge_admin_mgmt_")
os.environ.pop("MYSQL_ADDRESS", None)

import db
import emailer
import main
from fastapi import HTTPException

ok = []


def check(name, cond, extra=""):
    ok.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name, extra)


def expect_http(name, code, fn):
    try:
        fn()
    except HTTPException as e:
        check(name, e.status_code == code, f"status={e.status_code} detail={e.detail}")
    else:
        check(name, False, "未抛出 HTTPException")


async def expect_http_async(name, code, fn):
    try:
        result = fn()
        if inspect.isawaitable(result):
            await result
    except HTTPException as e:
        check(name, e.status_code == code, f"status={e.status_code} detail={e.detail}")
    else:
        check(name, False, "未抛出 HTTPException")


legacy = sqlite3.connect(db.DB_PATH)
legacy.executescript("""
CREATE TABLE users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  openid TEXT UNIQUE NOT NULL,
  name TEXT DEFAULT '',
  room TEXT DEFAULT '',
  role TEXT NOT NULL DEFAULT 'student',
  email TEXT UNIQUE,
  web_username TEXT UNIQUE,
  student_id TEXT
);
INSERT INTO users(openid,name,room,role,email,web_username,student_id)
VALUES('legacy-user','旧账号','1-001','student','legacy@example.com','202300000001','202300000001');
""")
legacy.close()
db.init()

indexes = db.conn().execute("PRAGMA index_list(users)").fetchall()
email_unique = False
username_unique = False
for idx in indexes:
    if not idx[2]:
        continue
    cols = [r[2] for r in db.conn().execute(f'PRAGMA index_info("{idx[1]}")').fetchall()]
    if cols == ["email"]:
        email_unique = True
    if cols == ["web_username"]:
        username_unique = True
check("SQLite 迁移移除邮箱唯一索引", not email_unique)
check("SQLite 迁移移除网站账号唯一索引", not username_unique)
check("SQLite 迁移保留旧账号", db.conn().execute(
    "SELECT name FROM users WHERE openid='legacy-user'").fetchone()[0] == "旧账号")
check("老学生显示名回填为姓名", db.conn().execute(
    "SELECT web_username FROM users WHERE openid='legacy-user'").fetchone()[0] == "旧账号")
db.conn().execute("INSERT INTO users(openid,name,role,web_username) VALUES(?,?,?,?)",
                  ("dup-name-a", "同名", "student", "同名"))
db.conn().execute("INSERT INTO users(openid,name,role,web_username) VALUES(?,?,?,?)",
                  ("dup-name-b", "同名", "student", "同名"))
check("迁移后允许重名显示", db.conn().execute(
    "SELECT COUNT(*) FROM users WHERE web_username='同名'").fetchone()[0] == 2)
db.conn().execute("INSERT INTO users(openid,name,role,email) VALUES(?,?,?,?)",
                  ("dup-a", "重复A", "student", "shared@example.com"))
db.conn().execute("INSERT INTO users(openid,name,role,email) VALUES(?,?,?,?)",
                  ("dup-b", "重复B", "student", "shared@example.com"))
check("迁移后数据库允许重复邮箱", db.conn().execute(
    "SELECT COUNT(*) FROM users WHERE email='shared@example.com'").fetchone()[0] == 2)
check("迁移后数据库完整性正常", db.conn().execute("PRAGMA integrity_check").fetchone()[0] == "ok")

admin_cur = db.conn().execute(
    "INSERT INTO users(openid,name,room,building,role,web_username,password_hash) "
    "VALUES(?,?,?,?,?,?,?)",
    ("test-admin", "超管", "值班室", "主楼", "admin", "admin", main.hash_password("Admin@1234")))
admin = dict(db.conn().execute("SELECT * FROM users WHERE id=?", (admin_cur.lastrowid,)).fetchone())

manager = main.create_user(main.CreateUserReq(
    web_username="manager01", password="Manager@123", name="宿管一", room="2-201",
    building="主楼", email="shared@example.com"), admin)["user"]
check("新增账号默认宿管", manager["role"] == "manager")
check("新增账号强制首次改密", manager["must_change_password"] == 1)
check("新增账号写入密码哈希", main.verify_password(
    "Manager@123", db.conn().execute("SELECT password_hash FROM users WHERE id=?",
                                    (manager["id"],)).fetchone()[0]))
student = main.create_user(main.CreateUserReq(
    web_username="student01", password="Student@123", name="学生一", room="1-101",
    building="主楼", role="student", email="shared@example.com"), admin)["user"]
new_admin = main.create_user(main.CreateUserReq(
    web_username="admin02", password="Admin2@123", name="超管二", room="值班室",
    building="主楼", role="admin"), admin)["user"]
check("新增账号可选学生", student["role"] == "student")
check("新增账号可选超管", new_admin["role"] == "admin")
check("超管新增允许非校园且重复邮箱", db.conn().execute(
    "SELECT COUNT(*) FROM users WHERE email='shared@example.com'").fetchone()[0] >= 3)

expect_http("重复网站账号被拒", 400, lambda: main.create_user(main.CreateUserReq(
    web_username="manager01", password="Manager@123", name="重复", room="2-202",
    building="主楼"), admin))
expect_http("弱密码新增被拒", 400, lambda: main.create_user(main.CreateUserReq(
    web_username="weakuser", password="weak", name="弱密码", room="2-203",
    building="主楼"), admin))
expect_http("不存在楼宇新增被拒", 400, lambda: main.create_user(main.CreateUserReq(
    web_username="badbuilding", password="Manager@123", name="错楼", room="2-204",
    building="不存在"), admin))

main.admin_edit_user(admin["id"], main.AdminEditUserReq(email="shared@example.com"), admin)
main.admin_edit_user(manager["id"], main.AdminEditUserReq(email="shared@example.com"), admin)
check("超管可修改本人及他人为重复邮箱", db.conn().execute(
    "SELECT COUNT(*) FROM users WHERE email='shared@example.com' AND id IN (?,?)",
    (admin["id"], manager["id"])).fetchone()[0] == 2)
check("修改邮箱后重新标记未验证", db.conn().execute(
    "SELECT email_verified FROM users WHERE id=?", (manager["id"],)).fetchone()[0] == 0)
expect_http("超管修改邮箱仍校验格式", 400, lambda: main.admin_edit_user(
    manager["id"], main.AdminEditUserReq(email="not-an-email"), admin))
expect_http("未绑定邮箱不能自助重置", 400, lambda: main.send_email_code(
    main.SendCodeReq(email="someone@example.com", purpose="reset")))

dup_reset = "dup_reset@example.com"
main.admin_edit_user(admin["id"], main.AdminEditUserReq(email=dup_reset), admin)
main.admin_edit_user(manager["id"], main.AdminEditUserReq(email=dup_reset), admin)
expect_http("重复绑定邮箱不能自助找回", 400, lambda: main.send_email_code(
    main.SendCodeReq(email=dup_reset, purpose="reset")))

sent = []


def capture_mail(to, subject, body):
    m = re.search(r"验证码是：(\d{6})", body)
    sent.append((to, subject, body, m.group(1) if m else ""))


emailer.send_mail = capture_mail
main.send_email_code(main.SendCodeReq(email="anyone@example.com", purpose="register"))
check("自助注册接受任意邮箱", len(sent) == 1 and sent[-1][0] == "anyone@example.com")

emailer.send_code(dup_reset, "reset")
reset_code = sent[-1][3]
expect_http("重复邮箱即使验证码正确也不能重置", 400, lambda: main.web_reset_password(
    main.ResetPasswordReq(email=dup_reset, code=reset_code, new_password="Reset@1234")))

main.PI_LOCAL = ""


def ticket(user, name):
    main.LOGIN_TICKETS[name] = {
        "status": "confirmed", "user": dict(user), "created": main.time.time(),
        "confirmed_at": main.time.time(), "qr_text": ""}
    return name


student_ticket = ticket(student, "student-ticket")
manager_ticket = ticket(manager, "manager-ticket")


async def pause_checks():
    registered = await main.kiosk_create_item(main.KioskItemReq(
        name="暂停前学生物品", login_ticket=student_ticket), None)
    main.kiosk_confirm_store(registered["code"], None)
    check("暂停前学生标签可确认入库", db.conn().execute(
        "SELECT status FROM items WHERE code=?", (registered["code"],)).fetchone()[0] == "active")

    locked = await main.set_fridge_lock(main.FridgeLockReq(
        locked=True, building="主楼"), manager)
    check("宿管可暂停本楼学生存入", locked["locked"] and locked["fridge_id"] == "fridge-01")
    await expect_http_async("暂停后学生网页存入被拒", 403, lambda: main.create_item(
        main.ItemReq(name="网页存入", fridge_id="fridge-01"), student))
    await expect_http_async("暂停后学生触屏登记被拒", 403, lambda: main.kiosk_create_item(
        main.KioskItemReq(name="触屏存入", login_ticket=student_ticket,
                          fridge_id="fridge-01"), None))
    await expect_http_async("学生不能改选其他冰箱绕过暂停", 403,
                            lambda: main.kiosk_create_item(main.KioskItemReq(
                                name="绕过", login_ticket=student_ticket,
                                fridge_id="other-fridge"), None))

    c = db.conn()
    pending_code = main.gen_code()
    keep = main.batch.keep_until(main.date.today(), main.storage_days())
    c.execute(
        "INSERT INTO items(code,user_id,fridge_id,name,category,quantity,expire_at,status,"
        "stored_at,batch_no) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (pending_code, student["id"], "fridge-01", "暂停后学生待确认", "其他", 1, keep,
         "awaiting_scan", main.date.today().isoformat(),
         main.batch.batch_no(main.date.today())))
    await expect_http_async("暂停后已打印学生标签不能确认", 403,
                            lambda: main.kiosk_confirm_store(pending_code, None))
    check("被拦截的学生标签仍为待扫码", db.conn().execute(
        "SELECT status FROM items WHERE code=?", (pending_code,)).fetchone()[0] == "awaiting_scan")

    proxy = await main.kiosk_create_item(main.KioskItemReq(
        name="宿管代存", login_ticket=manager_ticket, fridge_id="fridge-01"), None)
    proxy_done = main.kiosk_confirm_store(proxy["code"], None)
    check("暂停期间宿管代存可确认", proxy_done["status"] == "pending_claim")
    web_proxy = await main.create_item(main.ItemReq(
        name="宿管网页代存", fridge_id="fridge-01"), manager)
    check("暂停期间宿管网页代存可用", db.conn().execute(
        "SELECT status FROM items WHERE id=?", (web_proxy["item_id"],)).fetchone()[0] == "active")

    main.request_unlock(registered["code"], student)
    check("暂停期间学生仍可发起取出", db.conn().execute(
        "SELECT COUNT(*) FROM unlock_commands WHERE code=?", (registered["code"],)).fetchone()[0] >= 2)
    kept = main.kiosk_takeout_done(main.TakeoutDoneReq(code=registered["code"], taken=False), None)
    check("取出后选择继续存放仍可用", kept["status"] == "active")
    taken = main.kiosk_takeout_done(main.TakeoutDoneReq(code=registered["code"], taken=True), None)
    check("取出后选择已取出仍可用", taken["status"] == "taken_out")

    resumed = await main.set_fridge_lock(main.FridgeLockReq(
        locked=False, building="主楼"), admin)
    check("超管可恢复学生存入", not resumed["locked"])
    resumed_item = await main.kiosk_create_item(main.KioskItemReq(
        name="恢复后学生物品", login_ticket=student_ticket), None)
    main.kiosk_confirm_store(resumed_item["code"], None)
    check("恢复后学生可重新存入", db.conn().execute(
        "SELECT status FROM items WHERE code=?", (resumed_item["code"],)).fetchone()[0] == "active")


asyncio.run(pause_checks())

n_fail = sum(1 for _, v in ok if not v)
print(f"\n===== 账号与暂停服务回归: {len(ok)-n_fail}/{len(ok)} 通过 =====")
raise SystemExit(1 if n_fail else 0)
