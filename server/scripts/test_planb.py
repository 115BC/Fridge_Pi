"""方案B 同机回归测试：登记->打印->Pi自动开锁->拍照盘点->待认领流转->自动提醒。
运行前提: server(8001) 与 pi(8000) 已按方案B配置启动。
"""
import io
import time
import uuid
import httpx
from qrcode import make as qr_make
from PIL import Image

B = "http://127.0.0.1:8001"
P = "http://127.0.0.1:8000"
c = httpx.Client(timeout=10)
ok = []


def check(name, cond, extra=""):
    ok.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name, extra)


# 等待服务
for _ in range(30):
    try:
        c.get(B + "/healthz"); c.get(P + "/healthz"); break
    except Exception:
        time.sleep(1)

def login(code, **kw):
    r = c.post(B + "/api/v1/wx/login", json={"code": code, **kw})
    r.raise_for_status()
    return r.json()

H = lambda t: {"Authorization": "Bearer " + t}
stu = login("dev:stuA", name="小A", room="2-201", building="主楼")
mgr = login("dev:mgrA", name="王超管", room="值班室", building="主楼")     # 先建账号
import sqlite3
from pathlib import Path
_db = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
# 开发登录 openid 形态为 "dev_" + 登录码去掉 "dev:" 前缀（dev:mgrA -> dev_mgrA），见 main.py 的 wx/login
_db.execute("UPDATE users SET role='admin' WHERE openid='dev_mgrA'")
_db.execute("INSERT OR IGNORE INTO buildings(name,fridge_id) VALUES('东楼','fridge-02')")
_db.execute("INSERT OR IGNORE INTO users(openid,name,room,role,building) VALUES('dev_mgrB','李宿管','值班室2','manager','东楼')")
_db.execute("UPDATE users SET role='manager' WHERE openid='dev_mgrB'")
# 李宿管固定归属东楼：全新库首登会绑主楼，分楼/跨楼用例须自包含，不依赖历史库状态
_db.execute("UPDATE users SET building='东楼' WHERE openid='dev_mgrB'")
# 复位小D：上一轮可能已绑楼/已建物品，否则"绑定必选楼宇"用例会因持久库状态而失真
_db.execute("DELETE FROM items WHERE user_id IN (SELECT id FROM users WHERE openid='dev_stuD')")
_db.execute("DELETE FROM users WHERE openid='dev_stuD'")
# 复位小A：上一轮残留 active 物品可能已达额度上限，登记用例会被 400 拒掉
_db.execute("DELETE FROM items WHERE user_id IN (SELECT id FROM users WHERE openid='dev_stuA')")
# 上一轮 6f 会给小A绑邮箱，导致本轮"清理缺邮箱记录原因"用例失真
_db.execute("UPDATE users SET email=NULL, email_verified=0 WHERE openid='dev_stuA'")
# 复位上锁/排队/呼叫与存放天数，保证本轮断言可重复
_db.execute("DELETE FROM queue")
_db.execute("DELETE FROM calls")
_db.execute("DELETE FROM settings WHERE key LIKE 'fridge_locked:%'")
_db.execute("DELETE FROM settings WHERE key='storage_days'")
_db.commit(); _db.close()
mgr = login("dev:mgrA", name="王超管", room="值班室", building="主楼")
mgr2 = login("dev:mgrB", name="李宿管", room="值班室2", building="主楼")

# 1. 屏幕扫码登录 -> 触控屏登记（只建待入库台账+打印）-> 扫码确认入库 -> 开锁
import datetime, yaml
_pisec = yaml.safe_load(open(Path(__file__).resolve().parent.parent / "config.yaml", encoding="utf-8"))["security"]["pi_secret"]
PS = {"X-Pi-Secret": _pisec}
_today = datetime.date.today()
_k = (_today - datetime.date(2026, 1, 1)).days % 16
exp_batch = _k + 1 if _k < 8 else _k + 3
exp_keep = (_today + datetime.timedelta(days=6)).isoformat()
t = c.post(B + "/api/v1/kiosk/login/start", json={}, headers=PS).json()["ticket"]
cf = c.post(B + "/api/v1/kiosk/login/confirm", json={"ticket": t}, headers=H(stu["token"]))
check("屏幕登录码确认", cf.status_code == 200, str(cf.json()))
st1 = c.get(B + "/api/v1/kiosk/login/status", params={"ticket": t}).json()
check("登录状态 confirmed 且身份正确", st1["status"] == "confirmed" and st1["user"]["name"] == "小A", str(st1))
check("登录状态带角色(满柜分流用)", st1["user"].get("role") == "student", str(st1))
qr = c.get(B + "/api/v1/kiosk/login/qr", params={"ticket": t})
check("登录二维码 PNG", qr.status_code == 200 and qr.content[:4] == b"\x89PNG")
r = c.post(B + "/api/v1/kiosk/items", json={"name": "酸奶",
                                            "category": "奶制品", "login_ticket": t}, headers=PS).json()
code_a, item_a = r["code"], r["item_id"]
check("登记只建待入库(awaiting_scan)", r.get("status") == "awaiting_scan", str(r)[:120])
check("登记批次编号/存放至", r.get("batch_no") == exp_batch and r.get("keep_until") == exp_keep,
      f"{r.get('batch_no')}/{r.get('keep_until')}")
check("登记触发打印(方案B)", r["print"] == "queued", f"print={r['print']}")
mine = c.get(B + "/api/v1/items/mine", headers=H(stu["token"])).json()["items"]
check("未扫码确认前不在学生台账", not any(i["id"] == item_a for i in mine))
un_pre = c.post(B + "/api/v1/kiosk/unlock", json={"code": code_a}, headers=PS)
check("未确认入库不能开锁 400", un_pre.status_code == 400, str(un_pre.status_code))
cf1 = c.post(B + f"/api/v1/kiosk/items/{code_a}/confirm-store", json={}, headers=PS).json()
check("扫码确认入库转正式", cf1.get("ok") and cf1.get("status") == "active", str(cf1)[:90])
mine = c.get(B + "/api/v1/items/mine", headers=H(stu["token"])).json()["items"]
check("确认后归属登录者", any(i["id"] == item_a for i in mine))
bad = c.post(B + "/api/v1/kiosk/items", json={"name": "无主物", "login_ticket": ""}, headers=PS)
check("未屏幕登录被拒 400", bad.status_code == 400, str(bad.status_code))
mi = c.get(B + "/api/v1/kiosk/my-items", params={"login_ticket": t}).json()
check("屏幕我的物品列表", any(i["id"] == item_a for i in mi["items"]))

# 2. 确认入库后下发开锁（人就在冰箱前）；再登记第二件供盘点
st = {}
for _ in range(15):
    st = c.get(B + f"/api/v1/items/{item_a}/unlock", headers=H(stu["token"])).json()
    if st["status"] in ("unlocked", "rejected", "expired"):
        break
    time.sleep(1)
check("确认入库后 Pi 轮询执行开锁", st.get("status") == "unlocked", str(st))
r2 = c.post(B + "/api/v1/kiosk/items", json={"name": "苹果",
       "category": "水果", "login_ticket": t}, headers=PS).json()
code_b, item_b = r2["code"], r2["item_id"]
cf2 = c.post(B + f"/api/v1/kiosk/items/{code_b}/confirm-store", json={}, headers=PS).json()
check("第二件扫码确认入库", cf2.get("status") == "active", str(cf2)[:80])

# 2.5 宿管触控屏登记 -> 确认后进待认领区 -> 学生扫码认领（一人一主）
t2 = c.post(B + "/api/v1/kiosk/login/start", json={}, headers=PS).json()["ticket"]
c.post(B + "/api/v1/kiosk/login/confirm", json={"ticket": t2}, headers=H(mgr["token"]))
r5 = c.post(B + "/api/v1/kiosk/items", json={"name": "无主牛奶",
          "category": "奶制品", "login_ticket": t2}, headers=PS).json()
check("宿管登记先进待入库", r5.get("status") == "awaiting_scan", str(r5)[:80])
cf5 = c.post(B + f"/api/v1/kiosk/items/{r5['code']}/confirm-store", json={}, headers=PS).json()
check("宿管确认后进待认领区", cf5.get("status") == "pending_claim", str(cf5))
cl = c.post(B + f"/api/v1/items/{r5['code']}/claim", json={}, headers=H(stu["token"])).json()
check("学生扫码认领成功", cl.get("ok") and cl.get("name") == "无主牛奶", str(cl))
mine2 = c.get(B + "/api/v1/items/mine", headers=H(stu["token"])).json()["items"]
check("认领后进入学生台账", any(i["code"] == r5["code"] for i in mine2))
cl2 = c.post(B + f"/api/v1/items/{r5['code']}/claim", json={}, headers=H(mgr2["token"]))
check("重复认领被拒 400", cl2.status_code == 400, str(cl2.status_code))
td = c.post(B + "/api/v1/kiosk/takeout-done", json={"code": r5["code"], "taken": True}, headers=PS).json()
check("取出确认页-已取出归档", td.get("status") == "taken_out", str(td))
td2 = c.post(B + "/api/v1/kiosk/takeout-done", json={"code": code_a, "taken": False}, headers=PS).json()
check("取出确认页-继续存放不改状态", td2.get("status") == "active", str(td2))

# 3. 拍照盘点：合成照片（2个真实标签 + 1个台账没有的码）
img = Image.new("RGB", (900, 300), "white")
for i, code in enumerate([code_a, code_b, "FAKE0001"]):
    q = qr_make(code).resize((260, 260))
    img.paste(q, (10 + i * 295, 10))
buf = io.BytesIO()
img.save(buf, format="PNG")
buf.seek(0)
resp = c.post(B + "/api/v1/stocktake", headers=H(mgr["token"]),
              files={"file": ("p.png", buf, "image/png")},
              data={"fridge_id": "fridge-01"})
d = resp.json()
check("盘点: 命中2件", {x["code"] for x in d["found"]} == {code_a, code_b}, str(d.get("found")))
check("盘点: 无登记标签1个", d["unknown_codes"] == ["FAKE0001"], str(d["unknown_codes"]))
check("盘点: 照片可回看", d["photo_url"].startswith("/photos/"))

# 4. 待认领流转
a = c.post(B + f"/api/v1/items/{item_b}/action", json={"action": "pending_claim"},
           headers=H(mgr["token"])).json()
lst = c.get(B + "/api/v1/items?status=pending_claim", headers=H(mgr["token"])).json()
check("移入待认领区", a.get("ok") and any(i["id"] == item_b for i in lst["items"]))
r3 = c.post(B + f"/api/v1/items/{item_b}/action", json={"action": "removed", "note": "公示3天到期清理"},
            headers=H(mgr["token"])).json()
check("清理留痕", r3.get("status") == "removed")
check("依规清理自动发提醒(缺邮箱记录原因)", isinstance(r3.get("mail"), dict)
      and "未绑定" in (r3["mail"].get("msg") or ""), str(r3.get("mail")))

# 4.5 学生自我管理 + 体积/容量/排序（双角色与新增能力）
den4 = c.post(B + f"/api/v1/items/{item_a}/action", json={"action": "expire", "value": "2026-12-31"},
              headers=H(stu["token"]))
check("学生改存放至被拒 403", den4.status_code == 403, str(den4.status_code))
den4b = c.post(B + f"/api/v1/items/{item_a}/action", json={"action": "expire", "value": "2026-12-31"},
               headers=H(mgr2["token"]))
check("宿管改存放至被拒 403", den4b.status_code == 403, str(den4b.status_code))
r4 = c.post(B + f"/api/v1/items/{item_a}/action", json={"action": "expire", "value": "2026-12-31"},
            headers=H(mgr["token"])).json()
check("超管改存放至(通用动作)", r4.get("expire_at") == "2026-12-31", str(r4))
ku_den = c.post(B + f"/api/v1/items/{item_a}/keep-until", json={"keep_until": "2026-12-30"},
                headers=H(mgr2["token"]))
check("宿管用存放至接口被拒 403", ku_den.status_code == 403, str(ku_den.status_code))
ku_ok = c.post(B + f"/api/v1/items/{item_a}/keep-until", json={"keep_until": "2026-12-31"},
               headers=H(mgr["token"]))
check("超管改存放至接口", ku_ok.status_code == 200 and ku_ok.json().get("keep_until") == "2026-12-31",
      str(ku_ok.json()))
ku_bad = c.post(B + f"/api/v1/items/{item_a}/keep-until", json={"keep_until": "2026/12/31"},
                headers=H(mgr["token"]))
check("存放至格式校验 400", ku_bad.status_code == 400, str(ku_bad.status_code))
q404 = c.post(B + "/api/v1/users/999999/quota", json={"quota": 8}, headers=H(mgr["token"]))
check("额度接口(不存在用户404)", q404.status_code == 404, str(q404.status_code))
c.post(B + f"/api/v1/items/{item_a}/volume", json={"volume_ml": 2500}, headers=H(mgr["token"]))
r5 = c.post(B + f"/api/v1/items/{item_a}/action", json={"action": "taken"}, headers=H(stu["token"])).json()
arch = c.get(B + "/api/v1/items?status=archived&sort=volume", headers=H(mgr["token"])).json()
check("取出登记->归档", r5.get("status") == "taken_out"
      and any(i["id"] == item_a for i in arch["items"]))
check("体积修正生效", any(i["id"] == item_a and i["vol_est_ml"] == 2500 for i in arch["items"]))
vols = [i["vol_est_ml"] for i in arch["items"]]
check("按体积降序", vols == sorted(vols, reverse=True), str(vols))
cap = c.get(B + "/api/v1/capacity", headers=H(stu["token"])).json()
check("容量接口", cap.get("capacity_ml", 0) >= 1000 and "used_ml" in cap, str(cap))
r6 = c.post(B + "/api/v1/capacity", json={"capacity_ml": 130000}, headers=H(mgr["token"])).json()
check("宿管改总容量", r6.get("capacity_ml") == 130000)
rden = c.post(B + "/api/v1/capacity", json={"capacity_ml": 130000}, headers=H(stu["token"]))
check("学生改容量被拒", rden.status_code == 403, str(rden.status_code))
bad = c.post(B + "/api/v1/users/%d/role" % 999999, json={"role": "admin"}, headers=H(mgr["token"]))
check("超管改角色接口可用(不存在用户404)", bad.status_code == 404, str(bad.status_code))
den = c.get(B + "/api/v1/users", headers=H(mgr2["token"]))
check("宿管可查看学生列表(分楼管理)", den.status_code == 200 and "users" in den.json(),
      str(den.status_code))
den2 = c.get(B + "/api/v1/debug/events", headers=H(mgr2["token"]))
check("宿管查日志被拒 403", den2.status_code == 403, str(den2.status_code))
okitems = c.get(B + "/api/v1/items", headers=H(mgr2["token"]))
check("宿管仍可管理物品", okitems.status_code == 200)
qr = c.get(B + f"/api/v1/items/{item_a}/qr", headers=H(stu["token"])).json()
check("取物二维码PNG", qr.get("code") == code_a and len(qr.get("png_base64", "")) > 100)

# 5. 自动提醒：只保留到期前 1 天（存放第 6 天）那一次，不再每天推临期/超期
_main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
check("自动提醒只保留到期前1天(无每日临期/超期批次)",
      "auto_remind_loop" not in _main_src and "run_preexpire_reminders()" in _main_src)

# 5.5 楼宇：绑定必选/不可自助改楼/超管改楼/宿管跨楼/按楼过滤与容量分机
bl = c.get(B + "/api/v1/buildings").json()
check("楼宇列表公开可取(未登录)", any(b["name"] == "主楼" for b in bl.get("buildings", [])), str(bl)[:80])
no_b = c.post(B + "/api/v1/wx/login", json={"code": "dev:stuD"})
check("绑定时缺楼宇被拒", no_b.status_code == 400 and "NEED_BIND" in no_b.text, str(no_b.status_code))
bad_b = c.post(B + "/api/v1/wx/login", json={"code": "dev:stuD", "name": "小D", "room": "4-404",
                                             "building": "不存在楼"})
check("绑定时乱填楼宇被拒", bad_b.status_code == 400, str(bad_b.status_code))
stuD = login("dev:stuD", name="小D", room="4-404", building="主楼")
uid_d = stuD["user"]["id"]
c.post(B + "/api/v1/admin/buildings", json={"name": "东楼", "fridge_id": "fridge-02"},
       headers=H(mgr["token"]))
c.post(B + "/api/v1/admin/buildings", json={"name": "东楼", "fridge_id": "fridge-x"},
       headers=H(mgr["token"]))
after = login("dev:stuD", building="东楼")
check("已绑学生登录改楼无效(仍需宿管/超管)", after["user"]["building"] == "主楼", str(after["user"]["building"]))
mv_b = c.post(B + f"/api/v1/users/{uid_d}/building", json={"building": "东楼"}, headers=H(mgr2["token"]))
check("宿管可改学生楼宇(登记修正后的兜底)", mv_b.status_code == 200, str(mv_b.status_code))
mv = c.post(B + f"/api/v1/users/{uid_d}/building", json={"building": "东楼"}, headers=H(mgr["token"]))
check("超管可改学生楼宇", mv.status_code == 200)
prof = c.put(B + "/api/v1/me", json={"name": "小D", "room": "4-405"}, headers=H(stuD["token"]))
check("学生自助改姓名寝室", prof.json().get("user", {}).get("room") == "4-405", str(prof.status_code))
it_d = c.post(B + "/api/v1/items", json={"name": "楼测酸奶", "category": "奶制品", "quantity": 1,
                                         "expire_at": exp_keep}, headers=H(stuD["token"])).json()
east = c.get(B + "/api/v1/items?building=东楼", headers=H(mgr2["token"])).json()["items"]
main = c.get(B + "/api/v1/items?building=主楼", headers=H(mgr2["token"])).json()["items"]
check("学生自助登记自动归属本楼冰箱",
      any(i["id"] == it_d["item_id"] for i in east) and not any(i["id"] == it_d["item_id"] for i in main))
us_e = c.get(B + "/api/v1/users?building=东楼", headers=H(mgr2["token"])).json()["users"]
check("宿管按楼筛学生(跨楼切换)", any(u["id"] == uid_d for u in us_e))
prof2 = c.post(B + f"/api/v1/users/{uid_d}/profile", json={"name": "小D", "room": "4-406"},
               headers=H(mgr2["token"]))
check("宿管代改学生姓名寝室", prof2.status_code == 200)
cap2 = c.post(B + "/api/v1/capacity", json={"capacity_ml": 200000, "fridge_id": "fridge-02"},
              headers=H(mgr2["token"])).json()
cap2g = c.get(B + "/api/v1/capacity?fridge_id=fridge-02", headers=H(mgr2["token"])).json()
cap1g = c.get(B + "/api/v1/capacity?fridge_id=fridge-01", headers=H(mgr2["token"])).json()
check("容量按楼(冰箱)独立", cap2.get("capacity_ml") == 200000 and cap2g.get("capacity_ml") == 200000
      and cap1g.get("capacity_ml") != 200000, f"{cap2g.get('capacity_ml')}/{cap1g.get('capacity_ml')}")
ct = c.post(B + "/api/v1/admin/contact", json={"value": "微信号 fridge-admin"}, headers=H(mgr["token"]))
bl2 = c.get(B + "/api/v1/buildings").json()
check("超管联系方式可设可见", ct.status_code == 200 and bl2.get("admin_contact") == "微信号 fridge-admin")
rm1 = c.post(B + "/api/v1/reminders", json={"building": "东楼", "item_ids": [it_d["item_id"]]},
             headers=H(mgr2["token"])).json()
check("提醒按楼(缺邮箱跳过并给原因)", rm1.get("total") == 1 and rm1.get("sent") == 0
      and "未绑定" in ((rm1.get("results") or [{}])[0].get("msg") or ""), str(rm1)[:150])
rm2 = c.post(B + "/api/v1/reminders", json={"item_ids": [it_d["item_id"]]}, headers=H(mgr2["token"])).json()
check("在库物品可单独提醒(不用先清理)", rm2.get("total") == 1 and rm2.get("sent") == 0
      and "未绑定" in ((rm2.get("results") or [{}])[0].get("msg") or ""), str(rm2)[:150])
_db2 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
_db2.execute("UPDATE users SET email='dev_stuD@example.com', email_verified=1 "
             "WHERE openid='dev_stuD'")
_db2.commit(); _db2.close()
rm3 = c.post(B + "/api/v1/reminders", json={"item_ids": [it_d["item_id"]]}, headers=H(mgr2["token"])).json()
check("已验证邮箱提醒计入成功", rm3.get("total") == 1 and rm3.get("sent") == 1, str(rm3)[:150])
_db3 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
_db3.execute("UPDATE users SET email=NULL, email_verified=0 WHERE openid='dev_stuD'")
_db3.commit(); _db3.close()
er = c.get(B + "/api/v1/email-readiness", headers=H(mgr2["token"]))
check("邮件收件人缺失清单可查", er.status_code == 200 and er.json().get("count", 0) >= 1, str(er)[:100])
check("缺邮箱清单不含系统账号「未认领」",
      not any(u.get("name") == "未认领" for u in er.json().get("missing", [])),
      str(er.json().get("missing"))[:100])
c.post(B + "/api/v1/admin/buildings", json={"name": "临时楼", "fridge_id": "fridge-tmp"},
       headers=H(mgr["token"]))
del_ok = c.delete(B + "/api/v1/admin/buildings/临时楼", headers=H(mgr["token"]))
del_den = c.delete(B + "/api/v1/admin/buildings/主楼", headers=H(mgr["token"]))
check("空楼可删/有人楼拒删", del_ok.status_code == 200 and del_den.status_code == 400,
      f"{del_ok.status_code}/{del_den.status_code}")
c.delete(B + "/api/v1/admin/buildings/东楼", headers=H(mgr["token"]))   # 还原：东楼有stuD应被拒
check("有学生的楼删不掉(再次确认)", c.delete(B + "/api/v1/admin/buildings/东楼",
      headers=H(mgr["token"])).status_code == 400)

# 5.6 运维增强：照片落库 / 超期升级 / CSV导出 / 通知兜底 / 备份通道
_db2 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
ph_n = _db2.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
ph_name = _db2.execute("SELECT name FROM photos LIMIT 1").fetchone()
check("盘点照片已落库(发布不丢)", ph_n >= 1 and ph_name is not None, f"{ph_n} 张")
if ph_name:
    img = c.get(B + "/photos/" + ph_name[0])
    check("照片接口可读(JPEG)", img.status_code == 200 and img.content[:2] == b"\xff\xd8")
_db2.execute("UPDATE items SET escalated=1 WHERE id=?", (it_d["item_id"],)); _db2.commit()
esc = c.get(B + "/api/v1/items?escalated=1", headers=H(mgr2["token"])).json()
check("超期待处理筛选", any(i["id"] == it_d["item_id"] for i in esc["items"])
      and esc.get("escalated_count", 0) >= 1)
c.post(B + f"/api/v1/items/{it_d['item_id']}/action", json={"action": "expire", "value": exp_keep},
       headers=H(mgr["token"]))   # 超管改存放至会自动清 escalated
esc2 = c.get(B + "/api/v1/items?escalated=1", headers=H(mgr2["token"])).json()
check("超管处理后自动移出待办", not any(i["id"] == it_d["item_id"] for i in esc2["items"]))
csv_r = c.get(B + "/api/v1/export/items.csv?status=all", headers=H(mgr2["token"]))
check("台账CSV导出(含表头/楼宇列)", csv_r.status_code == 200 and "编码" in csv_r.text
      and "楼宇" in csv_r.text and "楼测酸奶" in csv_r.text, str(csv_r.status_code))
csv_b = c.get(B + "/api/v1/export/items.csv?status=all&building=东楼", headers=H(mgr2["token"]))
check("CSV按楼导出", "楼测酸奶" in csv_b.text and "酸奶" not in csv_b.text.replace("楼测酸奶", ""))
nt = c.get(B + "/api/v1/notifications/mine", headers=H(stuD["token"])).json()
check("学生通知历史(订阅兜底)", len(nt.get("notifications", [])) >= 1, str(nt)[:60])
bk = c.get(B + "/api/v1/admin/backup-rows", headers=PS).json()
check("备份通道(派拉取)", bk.get("tables", {}).get("users") and len(bk["tables"]["users"]) >= 4)
_db2.close()

# 5.7 开锁记录：操作人归属与权限
lg = c.get(B + "/api/v1/unlock_logs?limit=50", headers=H(mgr2["token"])).json()
check("开锁记录接口(宿管可见)", lg.get("logs") and len(lg["logs"]) >= 1)
ka = [x for x in lg["logs"] if x["code"] == code_a]
check("记录含物品/主人/操作人", ka and ka[0]["item_name"] == "酸奶"
      and ka[0]["owner_name"] == "小A" and ka[0]["actor"] == "kiosk"
      and ka[0]["actor_name"] == "屏幕输码/扫码", str(ka[0] if ka else lg)[:90])
den_logs = c.get(B + "/api/v1/unlock_logs", headers=H(stu["token"]))
check("学生查开锁记录被拒 403", den_logs.status_code == 403, str(den_logs.status_code))

# 5.8 待认领物品凭标签码开锁 + 断网补录
t2b = c.post(B + "/api/v1/kiosk/login/start", json={}, headers=PS).json()["ticket"]
c.post(B + "/api/v1/kiosk/login/confirm", json={"ticket": t2b}, headers=H(mgr["token"]))
r7 = c.post(B + "/api/v1/kiosk/items", json={"name": "无主面包",
          "category": "零食熟食", "login_ticket": t2b}, headers=PS).json()
cf7 = c.post(B + f"/api/v1/kiosk/items/{r7['code']}/confirm-store", json={}, headers=PS).json()
check("宿管登记第二件确认后待认领", cf7.get("status") == "pending_claim", str(cf7))
un7 = c.post(B + "/api/v1/kiosk/unlock", json={"code": r7["code"]}, headers=PS)
check("待认领物品凭标签码开锁", un7.status_code == 200
      and un7.json().get("status") == "pending_claim", str(un7.json()))
off_code = "OFF" + uuid.uuid4().hex[:6].upper()
off1 = c.post(B + "/api/v1/pi/offline-items", json={"items": [
    {"code": off_code, "name": "离线苹果", "category": "水果",
     "keep_until": exp_keep, "stored_at": _today.isoformat(), "batch_no": exp_batch},
    {"code": code_a, "name": "重复码", "category": "其他", "expire_at": exp_keep}]},
    headers=PS).json()
check("断网补录-新建并跳过已存在编码", off1.get("created") == [off_code]
      and off1.get("skipped") == [code_a], str(off1))
pend_list = c.get(B + "/api/v1/items?status=pending_claim", headers=H(mgr["token"])).json()
_off = next((i for i in pend_list["items"] if i["code"] == off_code), {})
check("补录物品进待认领区", bool(_off))
check("补录保留批次/存放至/存放日", _off.get("batch_no") == exp_batch
      and _off.get("expire_at") == exp_keep and _off.get("stored_at") == _today.isoformat(),
      str(_off)[:120])
off2 = c.post(B + "/api/v1/pi/offline-items", json={"items": [
    {"code": off_code, "name": "离线苹果", "category": "水果", "keep_until": exp_keep}]},
    headers=PS).json()
check("断网补录幂等(重复不同步两次)", off2.get("created") == []
      and off2.get("skipped") == [off_code], str(off2))
check("补录接口需派密钥", c.post(B + "/api/v1/pi/offline-items", json={"items": []},
      headers={}).status_code == 401)

# 5.9 满柜上锁 / 排队 / 提醒 / 呼叫 / 存放天数 / 批次编号
stt = c.get(B + "/api/v1/kiosk/state", params={"fridge_id": "fridge-01"}, headers=PS).json()
check("触控屏状态(未上锁/天数/批次)", stt.get("locked") is False and stt.get("storage_days") == 6
      and stt.get("batch_no") == exp_batch, str(stt))
check("触控屏状态接口需派密钥", c.get(B + "/api/v1/kiosk/state", headers={}).status_code == 401)
lock_den = c.post(B + "/api/v1/fridge/lock", json={"locked": True, "fridge_id": "fridge-01"},
                  headers=H(stu["token"]))
check("学生不能上锁 403", lock_den.status_code == 403, str(lock_den.status_code))
lk = c.post(B + "/api/v1/fridge/lock", json={"locked": True, "fridge_id": "fridge-01"},
            headers=H(mgr2["token"])).json()
check("宿管上锁(冰箱已满)", lk.get("locked") is True, str(lk))
t3 = c.post(B + "/api/v1/kiosk/login/start", json={}, headers=PS).json()["ticket"]
c.post(B + "/api/v1/kiosk/login/confirm", json={"ticket": t3}, headers=H(stu["token"]))
blocked = c.post(B + "/api/v1/kiosk/items", json={"name": "满柜酸奶", "category": "奶制品",
                 "login_ticket": t3}, headers=PS)
check("上锁后学生登记被拒 403", blocked.status_code == 403 and "已暂停学生存入" in blocked.text,
      str(blocked.status_code))
q1 = c.post(B + "/api/v1/kiosk/queue", json={"login_ticket": t3, "name": "排队酸奶",
            "category": "奶制品"}, headers=PS).json()
check("满柜排队登记(第1位)", q1.get("ok") and q1.get("position") == 1, str(q1))
check("排队不建台账", not any(i["name"] == "排队酸奶" for i in
      c.get(B + "/api/v1/items?status=active&q=" + "排队酸奶",
            headers=H(mgr["token"])).json()["items"]))
mq = c.get(B + "/api/v1/kiosk/my-queue", params={"login_ticket": t3, "fridge_id": "fridge-01"}).json()
check("屏幕查我的排队", mq.get("queue") and mq["queue"]["item_name"] == "排队酸奶", str(mq)[:90])
sq = c.get(B + "/api/v1/queue/mine", headers=H(stu["token"])).json()
check("小程序查我的排队+上锁状态", sq.get("queue") and sq.get("locked") is True, str(sq)[:90])
ql = c.get(B + "/api/v1/queue", headers=H(mgr2["token"])).json()["queue"]
check("宿管排队清单", any(x["id"] == q1["id"] for x in ql))
fst = c.get(B + "/api/v1/fridge/state?fridge_id=fridge-01", headers=H(mgr2["token"])).json()
check("宿管冰箱状态(排队人数)", fst.get("locked") is True and fst.get("queue_count") >= 1, str(fst))
nq = c.post(B + "/api/v1/queue/notify", json={"fridge_id": "fridge-01"},
            headers=H(mgr2["token"])).json()
check("手动通知排队学生", nq.get("sent") == 1, str(nq))
nq2 = c.post(B + "/api/v1/queue/notify", json={"fridge_id": "fridge-01"},
             headers=H(mgr2["token"])).json()
check("已通知的1小时内不重复", nq2.get("sent") == 0, str(nq2))
ul = c.post(B + "/api/v1/fridge/lock", json={"locked": False, "fridge_id": "fridge-01"},
            headers=H(mgr2["token"])).json()
check("宿管解除上锁", ul.get("locked") is False, str(ul))
open_again = c.post(B + "/api/v1/kiosk/queue", json={"login_ticket": t3, "name": "排队酸奶"},
                    headers=PS)
check("未上锁时不能排队 400", open_again.status_code == 400, str(open_again.status_code))
r8 = c.post(B + "/api/v1/kiosk/items", json={"name": "补存苹果", "category": "水果",
            "login_ticket": t3}, headers=PS).json()
c.post(B + f"/api/v1/kiosk/items/{r8['code']}/confirm-store", json={}, headers=PS)
qful = c.get(B + "/api/v1/queue?status=fulfilled", headers=H(mgr2["token"])).json()["queue"]
check("存入后排队自动完成", any(x["id"] == q1["id"] for x in qful), str([x["id"] for x in qful]))
c.post(B + "/api/v1/fridge/lock", json={"locked": True, "fridge_id": "fridge-01"},
       headers=H(mgr2["token"]))
q2 = c.post(B + "/api/v1/kiosk/queue", json={"login_ticket": t3, "name": "排队牛奶",
            "category": "奶制品"}, headers=PS).json()
check("再次排队(重新计数)", q2.get("position") == 1, str(q2))
cc = c.post(B + "/api/v1/queue/mine/cancel", headers=H(stu["token"])).json()
check("学生取消排队", cc.get("cancelled") is True, str(cc))
c.post(B + "/api/v1/fridge/lock", json={"locked": False, "fridge_id": "fridge-01"},
       headers=H(mgr2["token"]))

# 呼叫宿管（匿名，60 秒内同类型去重）
call1 = c.post(B + "/api/v1/kiosk/call", json={"fridge_id": "fridge-01", "kind": "unlock"},
               headers=PS).json()
check("匿名呼叫宿管", call1.get("ok") and call1.get("deduped") is False, str(call1))
call2 = c.post(B + "/api/v1/kiosk/call", json={"fridge_id": "fridge-01", "kind": "unlock"},
               headers=PS).json()
check("同类型60秒内去重", call2.get("deduped") is True, str(call2))
bad_call = c.post(B + "/api/v1/kiosk/call", json={"fridge_id": "fridge-01", "kind": "x"}, headers=PS)
check("未知呼叫类型 400", bad_call.status_code == 400, str(bad_call.status_code))
calls = c.get(B + "/api/v1/calls", headers=H(mgr2["token"])).json()
check("呼叫清单(带类型中文)", calls.get("open_count", 0) >= 1
      and any(x["kind_label"] == "申请开锁" for x in calls["calls"]), str(calls)[:100])
_open = next(x for x in calls["calls"] if x["kind"] == "unlock" and x["status"] == "open")
check("呼叫标记已处理", c.post(B + f"/api/v1/calls/{_open['id']}/done",
      headers=H(mgr2["token"])).status_code == 200)
check("处理后未处理数归零", c.get(B + "/api/v1/calls", headers=H(mgr2["token"])).json()
      .get("open_count") == 0)

# 默认存放天数（超管可改）
sd = c.get(B + "/api/v1/settings/storage-days", headers=H(mgr2["token"])).json()
check("宿管读存放天数", sd.get("days") == 6, str(sd))
check("学生读存放天数被拒", c.get(B + "/api/v1/settings/storage-days",
      headers=H(stu["token"])).status_code == 403)
check("宿管改存放天数被拒 403", c.post(B + "/api/v1/settings/storage-days", json={"days": 5},
      headers=H(mgr2["token"])).status_code == 403)
sd_ok = c.post(B + "/api/v1/settings/storage-days", json={"days": 5}, headers=H(mgr["token"])).json()
check("超管改存放天数", sd_ok.get("days") == 5, str(sd_ok))
check("新天数生效到触控屏", c.get(B + "/api/v1/kiosk/state", headers=PS).json()
      .get("storage_days") == 5)
check("天数越界被拒 400", c.post(B + "/api/v1/settings/storage-days", json={"days": 99},
      headers=H(mgr["token"])).status_code == 400)
c.post(B + "/api/v1/settings/storage-days", json={"days": 6}, headers=H(mgr["token"]))

# 打印后 5 分钟未扫码确认自动作废
r9 = c.post(B + "/api/v1/kiosk/items", json={"name": "超时面包", "category": "其他",
            "login_ticket": t3}, headers=PS).json()
check("超时用例登记待入库", r9.get("status") == "awaiting_scan", str(r9)[:80])
_db3 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
_db3.execute("UPDATE items SET created_at=datetime('now','localtime','-10 minutes') WHERE id=?",
             (r9["item_id"],))
_db3.commit(); _db3.close()
cf9 = c.post(B + f"/api/v1/kiosk/items/{r9['code']}/confirm-store", json={}, headers=PS)
check("超5分钟确认被拒 400", cf9.status_code == 400, str(cf9.status_code))

# 扫码超时即时取消（触控屏 30 秒未识别回首页并删除本次登记）
r10 = c.post(B + "/api/v1/kiosk/items", json={"name": "取消苹果", "category": "水果",
             "login_ticket": t3}, headers=PS).json()
check("取消用例登记待入库", r10.get("status") == "awaiting_scan", str(r10)[:80])
cx = c.post(B + f"/api/v1/kiosk/items/{r10['code']}/cancel-store", json={}, headers=PS).json()
check("超时取消作废待入库", cx.get("ok") and cx.get("status") == "cancelled", str(cx))
cf10 = c.post(B + f"/api/v1/kiosk/items/{r10['code']}/confirm-store", json={}, headers=PS)
check("取消后确认被拒 400", cf10.status_code == 400, str(cf10.status_code))
r10b = c.post(B + "/api/v1/kiosk/items", json={"name": "入库后取消", "category": "其他",
              "login_ticket": t3}, headers=PS).json()
c.post(B + f"/api/v1/kiosk/items/{r10b['code']}/confirm-store", json={}, headers=PS)
cx2 = c.post(B + f"/api/v1/kiosk/items/{r10b['code']}/cancel-store", json={}, headers=PS).json()
check("已入库不可取消(返回现状)", cx2.get("already") and cx2.get("status") == "active", str(cx2))
check("取消接口需 Pi 鉴权 401", c.post(B + f"/api/v1/kiosk/items/{r10['code']}/cancel-store",
      json={}).status_code == 401, "")

# 清理后提醒学生 / 无主物品不能提醒
cln = c.post(B + f"/api/v1/items/{item_b}/notify-cleaned", json={}, headers=H(mgr2["token"]))
check("清理留痕后可提醒学生", cln.status_code == 200, str(cln.status_code))
cln2 = c.post(B + f"/api/v1/items/{r7['item_id']}/notify-cleaned", json={}, headers=H(mgr2["token"]))
check("无主物品不能提醒 400", cln2.status_code == 400, str(cln2.status_code))

# 6. 心跳与锁状态
hb = c.get(B + "/api/v1/debug/pi", headers=H(mgr["token"])).json()["pi_nodes"]
check("Pi 心跳上报", hb and hb[0]["fridge_id"] == "fridge-01", str(hb))

# 6b. 设备监控：局域网 IP 上报 + 超管接口 + 上线/IP 变更留痕
# 用独立 fridge_id，避免与真实 Pi 的 10s 心跳互相覆盖
hb_body = {"fridge_id": "fridge-mon", "is_locked": True, "mock": True, "version": "test",
           "ip": "10.0.0.9", "hostname": "pi-mon", "uptime_s": 123,
           "nics": [{"name": "wlan0", "addrs": ["10.0.0.9"]}],
           "boot_id": "boot-" + uuid.uuid4().hex[:8]}
r = c.post(B + "/api/v1/pi/heartbeat", json=hb_body, headers=PS)
check("心跳带设备信息受理", r.status_code == 200, str(r.status_code))
nd = c.get(B + "/api/v1/admin/nodes", headers=H(mgr["token"])).json()
mon = [n for n in nd["nodes"] if n["fridge_id"] == "fridge-mon"]
check("设备监控返回 IP/主机名/网卡",
      mon and mon[0]["ip"] == "10.0.0.9" and mon[0]["hostname"] == "pi-mon"
      and mon[0]["nics"][0]["name"] == "wlan0", str(mon))
check("设备在线判定", mon and mon[0]["online"] is True and mon[0]["seconds_ago"] is not None, str(mon))
check("上线事件留痕",
      any(e["type"] == "pi_online" and e["actor"] == "fridge-mon" for e in nd["node_events"]), "")
hb_body["ip"] = "10.0.0.10"
c.post(B + "/api/v1/pi/heartbeat", json=hb_body, headers=PS)
nd2 = c.get(B + "/api/v1/admin/nodes", headers=H(mgr["token"])).json()
check("IP 变更事件留痕",
      any(e["type"] == "pi_ip_change" and "10.0.0.9 -> 10.0.0.10" in e["detail"]
          for e in nd2["node_events"]), "")
check("设备监控仅超管",
      c.get(B + "/api/v1/admin/nodes", headers=H(mgr2["token"])).status_code == 403, "")

# 6c. 供电监控：PMIC 电压/电流/功率上报 + throttled 解码 + 欠压/恢复留痕
hb_body["power"] = {"v": 5.14, "a_est": 1.2, "w": 6.2, "throttled": "0x0"}
c.post(B + "/api/v1/pi/heartbeat", json=hb_body, headers=PS)
nd3 = c.get(B + "/api/v1/admin/nodes", headers=H(mgr["token"])).json()
mon3 = [n for n in nd3["nodes"] if n["fridge_id"] == "fridge-mon"][0]
check("供电电压电流功率上报", mon3["power"]["v"] == 5.14 and mon3["power"]["w"] == 6.2,
      str(mon3.get("power")))
check("供电健康无告警旗标", mon3["power_flags"] == [], str(mon3["power_flags"]))
hb_body["power"].update(throttled="0x1", v=4.6)
c.post(B + "/api/v1/pi/heartbeat", json=hb_body, headers=PS)
nd4 = c.get(B + "/api/v1/admin/nodes", headers=H(mgr["token"])).json()
mon4 = [n for n in nd4["nodes"] if n["fridge_id"] == "fridge-mon"][0]
check("欠压旗标解码", "当前欠压" in mon4["power_flags"], str(mon4["power_flags"]))
check("欠压事件留痕",
      any(e["type"] == "pi_undervolt" and e["actor"] == "fridge-mon" for e in nd4["node_events"]), "")
hb_body["power"].update(throttled="0x10000", v=5.1)
c.post(B + "/api/v1/pi/heartbeat", json=hb_body, headers=PS)
nd5 = c.get(B + "/api/v1/admin/nodes", headers=H(mgr["token"])).json()
mon5 = [n for n in nd5["nodes"] if n["fridge_id"] == "fridge-mon"][0]
check("欠压恢复事件留痕",
      any(e["type"] == "pi_power_ok" and e["actor"] == "fridge-mon" for e in nd5["node_events"]), "")
check("历史欠压旗标保留", mon5["power_flags"] == ["曾欠压"], str(mon5["power_flags"]))
hb_body.pop("power")
c.post(B + "/api/v1/pi/heartbeat", json=hb_body, headers=PS)
nd6 = c.get(B + "/api/v1/admin/nodes", headers=H(mgr["token"])).json()
mon6 = [n for n in nd6["nodes"] if n["fridge_id"] == "fridge-mon"][0]
check("旧版心跳无供电字段兼容", mon6["power"] == {} and mon6["power_flags"] == [],
      str(mon6.get("power")))

# 6d. 网站账号密码登录（web/ 前端用）：与小程序 JWT 同格式、密码哈希不外泄
web_user = "webtest-" + uuid.uuid4().hex[:6]
web_pw = "WebTest@123"
web_uid = [u for u in c.get(B + "/api/v1/users", headers=H(mgr["token"])).json()["users"]
           if u["openid"] == "dev_stuA"][0]["id"]
r = c.post(B + f"/api/v1/admin/users/{web_uid}/web-account",
           json={"web_username": web_user, "password": web_pw}, headers=H(mgr["token"]))
check("超管开通网站账号", r.status_code == 200, str(r.status_code))
check("网站账号不能重复",
      c.post(B + f"/api/v1/admin/users/{mgr['user']['id']}/web-account",
             json={"web_username": web_user, "password": web_pw},
             headers=H(mgr["token"])).status_code == 400, "")
check("密码太短被拒",
      c.post(B + f"/api/v1/admin/users/{web_uid}/web-account",
             json={"web_username": web_user, "password": "123"},
             headers=H(mgr["token"])).status_code == 400, "")
check("密码错误登录失败",
      c.post(B + "/api/v1/web/login", json={"username": web_user, "password": "wrong"}).status_code == 401, "")
r = c.post(B + "/api/v1/web/login", json={"username": web_user, "password": web_pw})
check("网站账号密码登录成功", r.status_code == 200 and r.json()["role"] == "student",
      str(r.status_code))
web_token = r.json()["token"]
check("网站 JWT 可调用现有 API",
      c.get(B + "/api/v1/me", headers=H(web_token)).status_code == 200, "")
check("登录响应不泄漏密码哈希", "password_hash" not in str(r.json()), "")
check("改密需原密码",
      c.post(B + "/api/v1/web/change-password",
             json={"old_password": "wrong", "new_password": "NewPass@456"},
             headers=H(web_token)).status_code == 400, "")
check("改密后新密码可登录",
      c.post(B + "/api/v1/web/change-password",
             json={"old_password": web_pw, "new_password": "NewPass@456"},
             headers=H(web_token)).status_code == 200 and
      c.post(B + "/api/v1/web/login",
             json={"username": web_user, "password": "NewPass@456"}).status_code == 200, "")
check("用户列表不泄漏密码哈希",
      all("password_hash" not in u for u in
          c.get(B + "/api/v1/users", headers=H(mgr["token"])).json()["users"]), "")
# 6e. Pi 密钥 bootstrap：网站账号体系首次上线时由派上开账号（超管自己还没网站账号时的通路）
r = c.post(B + "/api/v1/admin/web-account-init",
           json={"web_username": "boot-" + uuid.uuid4().hex[:4], "password": "Boot@1234",
                 "openid": "dev_stuA"})
check("bootstrap 端点需 Pi 密钥", r.status_code == 401, str(r.status_code))
boot_un = "boot-" + uuid.uuid4().hex[:4]
r = c.post(B + "/api/v1/admin/web-account-init",
           json={"web_username": boot_un, "password": "Boot@1234", "openid": "dev_stuA"},
           headers=PS)
check("Pi 密钥可开通网站账号", r.status_code == 200 and r.json()["role"] == "student",
      str(r.status_code))
check("bootstrap 开通的账号可登录",
      c.post(B + "/api/v1/web/login",
             json={"username": boot_un, "password": "Boot@1234"}).status_code == 200, "")
check("bootstrap 强制改密标记生效",
      c.post(B + "/api/v1/web/login",
             json={"username": boot_un, "password": "Boot@1234"}).json()
      .get("must_change_password") is True, "")
check("bootstrap 未知 openid 被拒",
      c.post(B + "/api/v1/admin/web-account-init",
             json={"web_username": "x-" + uuid.uuid4().hex[:4], "password": "Boot@1234",
                   "openid": "no_such_openid"}, headers=PS).status_code == 404, "")

# 6f. 邮箱验证闭环：超管改邮箱后本人可发码验证 / 他人邮箱不能借用 / 超管可强制标记
import hashlib
_db4 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
_db4.row_factory = sqlite3.Row
sid_a = _db4.execute("SELECT id FROM users WHERE openid='dev_stuA'").fetchone()["id"]
own_email = f"a-{uuid.uuid4().hex[:6]}@example.com"
other_email = f"b-{uuid.uuid4().hex[:6]}@example.com"
_db4.execute("UPDATE users SET email=?, email_verified=0 WHERE id=?", (own_email, sid_a))
_db4.execute("UPDATE users SET email=?, email_verified=0 WHERE openid='dev_mgrB'", (other_email,))
_db4.commit(); _db4.close()

r = c.post(B + "/api/v1/email/send-code",
           json={"email": own_email, "purpose": "bind"}, headers=H(stu["token"]))
check("本人邮箱可发绑定验证码", r.status_code == 200, str(r.status_code))
r = c.post(B + "/api/v1/email/send-code",
           json={"email": other_email, "purpose": "bind"}, headers=H(stu["token"]))
check("他人邮箱不能发绑定验证码", r.status_code == 400, str(r.status_code))
r = c.post(B + "/api/v1/email/send-code", json={"email": other_email, "purpose": "bind"})
check("未登录不能给已绑定邮箱发码", r.status_code == 400, str(r.status_code))

new_email = f"c-{uuid.uuid4().hex[:6]}@example.com"
r = c.post(B + f"/api/v1/admin/users/{sid_a}/edit", json={"email": new_email},
           headers=H(mgr["token"]))
check("超管改邮箱后重置为未验证", r.status_code == 200
      and r.json()["user"]["email_verified"] == 0, str(r.json())[:120])
r = c.post(B + f"/api/v1/admin/users/{sid_a}/edit", json={"email_verified": 1},
           headers=H(mgr["token"]))
check("超管可标记邮箱已验证", r.status_code == 200
      and r.json()["user"]["email_verified"] == 1, str(r.json())[:120])
c.post(B + f"/api/v1/admin/users/{mgr2['user']['id']}/edit", json={"email": ""},
       headers=H(mgr["token"]))
r = c.post(B + f"/api/v1/admin/users/{mgr2['user']['id']}/edit", json={"email_verified": 1},
           headers=H(mgr["token"]))
check("无邮箱账号不能标记已验证", r.status_code == 400, str(r.status_code))

# 6g. 网站注册：必须选楼宇，验证码注册后楼宇/邮箱验证态落库
reg_email = f"reg-{uuid.uuid4().hex[:6]}@example.com"
reg_code = "654321"
_db5 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
_db5.execute("INSERT INTO email_codes(email,code_hash,purpose,expires_at,created_at) "
             "VALUES(?,?,?,datetime('now','localtime','+30 minutes'),datetime('now','localtime'))",
             (reg_email, hashlib.sha256(reg_code.encode()).hexdigest(), "register"))
_db5.commit(); _db5.close()
reg_body = {"name": "注册回归", "student_id": "reg" + uuid.uuid4().hex[:10],
            "room": "201", "email": reg_email, "code": reg_code, "password": "RegPass@123"}
check("网站注册缺楼宇被拒 400",
      c.post(B + "/api/v1/web/register", json=reg_body).status_code == 400)
check("网站注册楼宇不存在被拒 400",
      c.post(B + "/api/v1/web/register", json={**reg_body, "building": "不存在楼"})
      .status_code == 400)
r = c.post(B + "/api/v1/web/register", json={**reg_body, "building": "东楼"})
check("网站注册可选楼宇且邮箱已验证", r.status_code == 200
      and r.json()["user"]["building"] == "东楼"
      and r.json()["user"]["email_verified"] == 1, str(r.json())[:150])

# 6h. 已归档（已取出/已清理）恢复在库，宿管可操作
arch_end = c.get(B + "/api/v1/items?status=archived", headers=H(mgr2["token"])).json()
check("归档列表同时包含已取出和已清理",
      any(i["id"] == item_a for i in arch_end["items"])
      and any(i["id"] == item_b for i in arch_end["items"]), str(len(arch_end["items"])))
r = c.post(B + f"/api/v1/items/{item_b}/action", json={"action": "restore"},
           headers=H(mgr2["token"]))
check("宿管可把已清理物品恢复在库", r.status_code == 200 and r.json()["status"] == "active",
      str(r.json()))
_db6 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
cur = _db6.execute(
    "INSERT INTO items(code,user_id,fridge_id,name,status,created_at,expire_at,stored_at,batch_no) "
    "VALUES(?,?,?,?,?,datetime('now','localtime'),?,datetime('now','localtime'),1)",
    ("RT" + uuid.uuid4().hex[:6], sid_a, "fridge-01", "恢复测已取出", "taken_out", exp_keep))
rid_taken = cur.lastrowid
_db6.commit(); _db6.close()
r = c.post(B + f"/api/v1/items/{rid_taken}/action", json={"action": "restore"},
           headers=H(mgr2["token"]))
check("宿管可把已取出物品恢复在库", r.status_code == 200 and r.json()["status"] == "active",
      str(r.json()))
act_end = c.get(B + "/api/v1/items?status=active", headers=H(mgr2["token"])).json()
check("恢复后重新计入在库", any(i["id"] == rid_taken for i in act_end["items"]), "")
_db7 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
_db7.execute("DELETE FROM items WHERE id=?", (rid_taken,)); _db7.commit(); _db7.close()

# 6i. 学生触控屏登记时，以实际冰箱所在楼宇修正档案楼宇（注册选项仅初始值）
me_d = c.get(B + "/api/v1/me", headers=H(stuD["token"])).json()["user"]
check("小D登记前楼宇为东楼", me_d.get("building") == "东楼", str(me_d.get("building")))
t3 = c.post(B + "/api/v1/kiosk/login/start", json={}, headers=PS).json()["ticket"]
c.post(B + "/api/v1/kiosk/login/confirm", json={"ticket": t3}, headers=H(stuD["token"]))
r8 = c.post(B + "/api/v1/kiosk/items", json={"name": "楼宇修正测试", "login_ticket": t3,
                                             "fridge_id": "fridge-01"}, headers=PS).json()
_db8 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
row8 = _db8.execute("SELECT fridge_id FROM items WHERE id=?", (r8["item_id"],)).fetchone()
row8u = _db8.execute("SELECT building FROM users WHERE openid='dev_stuD'").fetchone()
_db8.execute("DELETE FROM items WHERE id=?", (r8["item_id"],))
_db8.execute("UPDATE users SET building='东楼' WHERE openid='dev_stuD'")
_db8.commit(); _db8.close()
check("登记实际入主楼冰箱 fridge-01", row8 is not None and row8[0] == "fridge-01",
      str(tuple(row8) if row8 else None))
check("登记后档案楼宇修正为主楼", row8u is not None and row8u[0] == "主楼",
      str(tuple(row8u) if row8u else None))

# 6j. 到期前1天提醒 / 一键清理过期 / 按标签码查询（扫码清理前置）
kiosk_src = (Path(__file__).resolve().parent.parent.parent / "pi" / "static" / "kiosk.html").read_text(encoding="utf-8")
check("屏幕显示标签号(到期日两位)而非批次号",
      "标签号 ${labelNo(d.keep_until)}" in kiosk_src
      and "编号 ${d.batch_no || \"-\"}" not in kiosk_src)
check("扫码取出后先弹确认页(不等门锁回执)",
      "if (r.sent) { hideTakeFail(); showConfirm(code, r.name, r.sentAt); return true; }" in kiosk_src
      and "const done = await waitUnlock(code, msgId, doneMsg, sentAt);" not in kiosk_src)
check("确认页只在本次开锁执行后才认门磁 cycle_done",
      "unlockDone = (lu.at || 0) >= confirmSentAt;" in kiosk_src
      and "const sentAt = Date.now() / 1000;" in kiosk_src
      and 'fetch("/api/last_unlock")' in kiosk_src)
check("关好门后先读 30 秒再回桌面(点按钮可立即完成)",
      "if (s.cycle_done) { startCfmClosed(); return; }" in kiosk_src
      and "cfmClosed = true; cfmCloseLeft = 30;" in kiosk_src
      and "function tickCfmClosed()" in kiosk_src)

_db9 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
pre_code = "PRE" + uuid.uuid4().hex[:5].upper()
exp_code = "EXP" + uuid.uuid4().hex[:5].upper()
scan_code = "SCN" + uuid.uuid4().hex[:5].upper()
_pre_user = _db9.execute("SELECT id FROM users WHERE openid='dev_stuD'").fetchone()[0]
_db9.execute("UPDATE users SET email='pre@example.com', email_verified=1 WHERE id=?", (_pre_user,))
for _code, _exp in [(pre_code, (datetime.date.today() + datetime.timedelta(days=1)).isoformat()),
                    (exp_code, (datetime.date.today() - datetime.timedelta(days=1)).isoformat()),
                    (scan_code, exp_keep)]:
    _db9.execute("INSERT INTO items(code,user_id,fridge_id,name,status,created_at,expire_at,stored_at,batch_no) "
                 "VALUES(?,?,?,?,?,datetime('now','localtime'),?,datetime('now','localtime'),1)",
                 (_code, _pre_user, "fridge-02", "清理测试", "active", _exp))
_db9.commit(); _db9.close()
pre_r = c.post(B + "/api/v1/reminders/preexpire", json={}, headers=H(mgr2["token"]))
check("到期前1天提醒可手动补发", pre_r.status_code == 200 and pre_r.json().get("total", 0) >= 1,
      str(pre_r.json())[:100])
_db10 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
_db10.execute("UPDATE users SET email=NULL, email_verified=0 WHERE openid='dev_stuD'")
pre_rows = _db10.execute("SELECT status,detail FROM reminders WHERE channel='preexpire' AND detail LIKE ?",
                         (f"%{pre_code}%",)).fetchall()
check("到期前1天提醒落库且成功送达", bool(pre_rows) and pre_rows[0][0] == 'sent'
      and '邮件已发送' in pre_rows[0][1], str(pre_rows)[:120])
_db10.close()
by = c.get(B + f"/api/v1/items/by-code/{scan_code}", headers=H(mgr2["token"]))
check("宿管可按标签码查物品(扫码清理前置)", by.status_code == 200
      and by.json().get("code") == scan_code and by.json().get("owner_name") == "小D",
      str(by.json())[:120])
by_den = c.get(B + f"/api/v1/items/by-code/{scan_code}", headers=H(stu["token"]))
check("学生不能按标签码查详情 403", by_den.status_code == 403, str(by_den.status_code))
clean = c.post(B + "/api/v1/items/clean-expired", json={"building": "东楼"}, headers=H(mgr2["token"]))
cl_item = next((r for r in clean.json().get("results", []) if r["code"] == exp_code), {})
check("一键清理当天过期物品(归档+邮件)", clean.status_code == 200
      and cl_item.get("mail", {}).get("sent") is True, str(clean.json())[:160])
_db11 = sqlite3.connect(Path(__file__).resolve().parent.parent / "data" / "fridge.db")
st_exp = _db11.execute("SELECT status FROM items WHERE code=?", (exp_code,)).fetchone()
_db11.execute("DELETE FROM items WHERE code IN (?,?,?)", (pre_code, exp_code, scan_code))
_db11.commit(); _db11.close()
check("过期清理后状态为 removed", st_exp is not None and st_exp[0] == "removed", str(st_exp))

n_fail = sum(1 for _, v in ok if not v)
print(f"\n===== 回归结果: {len(ok)-n_fail}/{len(ok)} 通过 =====")
raise SystemExit(1 if n_fail else 0)
