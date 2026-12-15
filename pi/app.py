import asyncio
import hashlib
import hmac
import json
import socket
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from lock import ElectromagneticLock
from camera import Camera
from classify import LocalClassifier, CATEGORIES
from printer import LabelPrinter

BASE_DIR = Path(__file__).resolve().parent
CFG = yaml.safe_load((BASE_DIR / "config.yaml").read_text(encoding="utf-8"))
EVENTS_FILE = BASE_DIR / "data" / "events.jsonl"
ITEMS_FILE = BASE_DIR / "data" / "items.jsonl"
OFFLINE_FILE = BASE_DIR / "data" / "offline_items.jsonl"
VERSION = "1.6"

lock = ElectromagneticLock(CFG["lock"]["gpio_pin"], mock=CFG["lock"]["mock"],
                           feedback_pin=CFG["lock"].get("feedback_gpio"),
                           pulse_seconds=CFG["lock"].get("pulse_seconds", 1.0),
                           relock_estimate=CFG["lock"].get("auto_relock_seconds", 60))
camera = Camera(mock=CFG["camera"]["mock"])
classifier = LocalClassifier()
printer = LabelPrinter(CFG["printer"]["name"], label_mm=CFG["printer"].get("label_mm", [40, 30]))
button = None
last_button_press: dict = {"at": 0.0}   # 物理按键冷却，防抖动重复触发
last_unlock: dict = {"code": "", "at": 0.0}   # 供触控屏取出页确认开锁已执行
door_watch: dict = {"unlocked_at": 0.0, "cycle_done": False,
                    "saw_open": False}   # 反馈线监控：一次真实开合门


def mark_unlocked(code: str):
    last_unlock.update({"code": code, "at": time.time()})
    door_watch.update(unlocked_at=time.time(), cycle_done=False, saw_open=False)


def log_event(event: str, code: str, detail: str = ""):
    EVENTS_FILE.parent.mkdir(exist_ok=True)
    entry = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event": event,
             "code": code, "detail": detail}
    with EVENTS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print(f"[event] {entry}")


def sign(code: str, ts: int) -> str:
    secret = CFG["security"]["secret"].encode()
    return hmac.new(secret, f"{code}|{ts}".encode(), hashlib.sha256).hexdigest()


# NAS 时间 - 本机时间。Pi 没有 RTC，开机初期 fake-hwclock 落后十几小时，
# 拿本机时间去比后端签发的 ts 会把正常令牌判成过期，所以用响应 Date 头校准。
CLOCK = {"offset": 0.0}


def _note_server_time(r) -> None:
    from email.utils import parsedate_to_datetime
    try:
        h = r.headers.get("date")
        if h:
            CLOCK["offset"] = parsedate_to_datetime(h).timestamp() - time.time()
    except Exception:
        pass


def verify_token(code: str, ts: int, token: str) -> None:
    max_age = CFG["security"]["max_token_age_seconds"]
    if abs(time.time() + CLOCK["offset"] - ts) > max_age:
        raise HTTPException(400, "令牌已过期，请重新在小程序登记")
    if not hmac.compare_digest(sign(code, ts), token):
        raise HTTPException(400, "令牌校验失败")


async def do_unlock(code: str, ts: int, token: str) -> dict:
    verify_token(code, ts, token)
    was_locked = lock.is_locked
    lock.unlock()
    mark_unlocked(code)
    log_event("unlock", code, "first" if was_locked else "again")
    return {"status": "unlocked", "code": code, "feedback": lock.has_feedback}


# ---------- 断网判定与离线登记 ----------
# 轮询成功即在线；超过 NET_STALE 秒没有成功才判离线（云托管冷启动会有几秒超时）
NET = {"online": True, "last_ok": time.time(), "last_err": ""}
NET_STALE = 10.0


def net_online() -> bool:
    return NET["online"] and time.time() - NET["last_ok"] <= NET_STALE


def load_offline_items() -> list[dict]:
    if not OFFLINE_FILE.exists():
        return []
    out = []
    for line in OFFLINE_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def save_offline_items(items: list[dict]):
    OFFLINE_FILE.parent.mkdir(exist_ok=True)
    tmp = OFFLINE_FILE.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items),
                   encoding="utf-8")
    tmp.replace(OFFLINE_FILE)


def offline_pending() -> list[dict]:
    # 旧队列没有 confirmed 字段（当时登记即入库），按已完成处理
    return [i for i in load_offline_items()
            if not i.get("synced") and i.get("confirmed", True)]


def new_offline_code(extra: set | None = None) -> str:
    used = {i.get("code") for i in load_offline_items()} | set(extra or ())
    while True:
        code = uuid.uuid4().hex[:8].upper()
        if code not in used:
            return code


# 与 server/batch.py 同一公式：16 天一轮，1-8 / 11-18 两组
BATCH_EPOCH = date(2026, 1, 1)
OFFLINE_STORAGE_DAYS = 6      # 断网时按默认存放天数


def batch_no(on: date) -> int:
    d = (on - BATCH_EPOCH).days % 16
    return d + 1 if d < 8 else d + 3


def keep_until(stored: date, days: int = OFFLINE_STORAGE_DAYS) -> str:
    return (stored + timedelta(days=days)).isoformat()


# 刚打印、还没扫码/输码入库的标签：5 分钟内有效
AWAITING: dict[str, dict] = {}
AWAIT_TTL = 300
MAX_BATCH_CLASSES = 5
MAX_QTY_PER_CLASS = 8


def remember_awaiting(code: str, **info):
    AWAITING[code] = {"at": time.time(), **info}
    now = time.time()
    for k in [k for k, v in AWAITING.items() if now - v["at"] > AWAIT_TTL]:
        AWAITING.pop(k, None)


def awaiting_info(code: str) -> dict | None:
    info = AWAITING.get(code)
    if not info:
        return None
    if time.time() - info["at"] > AWAIT_TTL:
        AWAITING.pop(code, None)
        return None
    return info


async def sync_offline_items(client: httpx.AsyncClient, base: str, headers: dict):
    """断网期间本地登记的物品 -> 联网后补录进后端待认领区（按标签编码幂等）。"""
    items = load_offline_items()
    # 只补录已扫码确认（真正放进冰箱）的；刚打印还没确认的不能进台账
    pend = [i for i in items if not i.get("synced") and i.get("confirmed", True)]
    if not pend:
        return
    keys = ("code", "name", "category", "keep_until", "expire_at",
            "quantity", "stored_quantity", "group_id", "fridge_id", "stored_at", "batch_no")
    # 离线记录没有 expire_at 键：不能带 None 过去，后端字段是 str 会 422
    payload = {"items": [{k: i.get(k) for k in keys if i.get(k) is not None}
                         for i in pend]}
    r = await client.post(f"{base}/api/v1/pi/offline-items", json=payload, headers=headers)
    if r.status_code != 200:
        print(f"[offline] 同步失败 HTTP {r.status_code}: {r.text[:120]}")
        return
    d = r.json()
    done = set(d.get("created", [])) | set(d.get("skipped", []))
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    items = load_offline_items()      # 重读：等待网络期间可能又登记了新的离线物品
    for i in items:
        if i.get("code") in done and not i.get("synced"):
            i["synced"] = True
            i["synced_at"] = now
    save_offline_items(items)
    log_event("offline_sync", ",".join(sorted(done)),
              f"created={len(d.get('created', []))} skipped={len(d.get('skipped', []))}")


BOOT_ID = uuid.uuid4().hex   # 进程级标识：服务重启即变，后端据此记一次 pi_online


def local_net_info() -> dict:
    """心跳附带的局域网信息。主 IP 用 UDP connect 选路（不发包），网卡列表走 ip -j addr。"""
    ip = ""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        pass
    finally:
        s.close()
    if not ip or ip.startswith("127."):
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = ""
    nics = []
    try:
        out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=3)
        for iface in json.loads(out.stdout or "[]"):
            addrs = [a["local"] for a in iface.get("addr_info", [])
                     if a.get("family") == "inet" and not a["local"].startswith("127.")]
            if addrs:
                nics.append({"name": iface.get("ifname", ""), "addrs": addrs})
    except Exception:
        nics = [{"name": "primary", "addrs": [ip]}] if ip else []
    try:
        uptime = int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:
        uptime = int(time.monotonic())
    return {"ip": ip, "hostname": socket.gethostname(), "nics": nics,
            "uptime_s": uptime, "boot_id": BOOT_ID}


def local_power_info() -> dict:
    """供电监控：Pi 5 的 PMIC 可读输入电压(EXT5V_V)与各路电流；其它机型只有 get_throttled。
    PMIC 没有输入电流轨(EXT5V_A)，输入电流按 Σ(轨电压×轨电流)/输入电压 估算（不含转换损耗，偏小）。"""
    info: dict = {"v": None, "a_est": None, "w": None, "throttled": ""}
    try:
        out = subprocess.run(["vcgencmd", "pmic_read_adc"],
                             capture_output=True, text=True, timeout=3).stdout
        rails = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 2 or "=" not in parts[1]:
                continue
            try:
                rails[parts[0]] = float(parts[1].split("=", 1)[1].rstrip("VA"))
            except ValueError:
                pass
        v = rails.get("EXT5V_V")
        if v:
            w = sum(rails[k[:-2] + "_V"] * rails[k] for k in rails
                    if k.endswith("_A") and k[:-2] + "_V" in rails)
            info.update(v=round(v, 3), w=round(w, 2), a_est=round(w / v, 3))
    except Exception:
        pass
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"],
                             capture_output=True, text=True, timeout=3).stdout
        info["throttled"] = out.strip().split("=")[-1]
    except Exception:
        pass
    return info


async def poll_backend():
    """树莓派只主动向外请求（内网无需开放端口），从小程序后端拉取待执行的解锁指令并上报心跳。"""
    base = CFG["backend"]["base_url"].rstrip("/")
    fridge_id = CFG["backend"]["fridge_id"]
    interval = CFG["backend"]["poll_interval_seconds"]
    hb_every = CFG["backend"].get("heartbeat_seconds", 10)
    headers = {"X-Pi-Secret": CFG["security"]["secret"]}
    last_hb = 0.0
    async with httpx.AsyncClient(timeout=5) as client:
        while True:
            try:
                r = await client.get(f"{base}/api/v1/pi/pending-unlocks",
                                     params={"fridge_id": fridge_id}, headers=headers)
                _note_server_time(r)
                for cmd in r.json().get("commands", []):
                    try:
                        await do_unlock(cmd["code"], cmd["ts"], cmd["token"])
                        ack = {"code": cmd["code"], "status": "unlocked"}
                    except HTTPException as e:
                        ack = {"code": cmd["code"], "status": "rejected", "reason": e.detail}
                    await client.post(f"{base}/api/v1/pi/unlock-result", json=ack, headers=headers)
                    log_event("backend_ack", ack["code"], ack["status"])
                NET.update(online=True, last_ok=time.time(), last_err="")
                if offline_pending():
                    await sync_offline_items(client, base, headers)
                now = time.time()
                if now - last_hb >= hb_every:
                    last_hb = now
                    await client.post(f"{base}/api/v1/pi/heartbeat", headers=headers, json={
                        "fridge_id": fridge_id, "is_locked": lock.is_locked,
                        "mock": lock.mock, "version": VERSION,
                        "power": local_power_info(), **local_net_info()})
            except Exception as e:
                NET.update(online=False, last_err=str(e) or type(e).__name__)
                print(f"[poll] 后端不可达: {NET['last_err']}")
            await asyncio.sleep(interval)


class UnlockRequest(BaseModel):
    code: str
    ts: int
    token: str


async def button_press():
    """实体按键按下：脉冲开锁（新锁关门自动回锁，状态以蓝白反馈线为准）。"""
    was_locked = lock.is_locked
    lock.unlock()
    mark_unlocked("button")
    log_event("button_unlock", "button", "first" if was_locked else "again")


def setup_button():
    global button
    pin = CFG["lock"].get("button_gpio")
    if pin in (None, ""):
        print("[button] 未配置 lock.button_gpio，按键不启用")
        return
    try:
        from gpiozero import Button
        loop = asyncio.get_running_loop()

        def _pressed():
            now = time.time()
            if now - last_button_press["at"] < 3.0:
                return
            last_button_press["at"] = now
            asyncio.run_coroutine_threadsafe(button_press(), loop)

        button = Button(pin, pull_up=True, bounce_time=0.2)
        button.when_pressed = _pressed
        print(f"[button] 实体按键已监听 GPIO{pin}（按下=开锁）")
    except Exception as e:
        print(f"[button] gpiozero 不可用，按键停用: {e}")


async def watch_door():
    """反馈线监控：开锁脉冲后必须先看到锁舌弹开（未锁），再看到压回（上锁），才算一次真实开合门。"""
    while True:
        try:
            if lock.has_feedback and door_watch["unlocked_at"] and not door_watch["cycle_done"]:
                if not lock.is_locked:
                    if not door_watch["saw_open"]:
                        door_watch["saw_open"] = True
                        log_event("door_open", last_unlock.get("code", ""), "检测到锁舌弹开")
                elif door_watch["saw_open"] and time.time() - door_watch["unlocked_at"] > 2:
                    door_watch["cycle_done"] = True
                    log_event("door_cycle", last_unlock.get("code", ""), "检测到门开过又关回")
        except Exception as e:
            print(f"[door] 监控异常: {e}")
        await asyncio.sleep(0.5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = None
    if CFG["backend"]["base_url"]:
        task = asyncio.create_task(poll_backend())
        print(f"[poll] 已启用后端轮询 -> {CFG['backend']['base_url']}")
    else:
        print("[poll] 未配置 backend.base_url，仅提供本地 API")
    door_task = asyncio.create_task(watch_door())
    lock.lock()
    setup_button()
    yield
    if task:
        task.cancel()
    door_task.cancel()
    await stop_preview()


app = FastAPI(title="fridge-pi 锁控服务", lifespan=lifespan)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/status")
def status():
    return {"is_locked": lock.is_locked, "mock": lock.mock, "button": button is not None}


SITE_PROBE_TIMEOUT = 2.0


def configured_site_urls() -> list[str]:
    web = CFG.get("web") or {}
    urls = [str(u).strip().rstrip("/") for u in (web.get("site_urls") or []) if str(u).strip()]
    legacy = str(web.get("site_url") or "").strip().rstrip("/")
    if legacy and legacy not in urls:
        urls.append(legacy)
    return urls


async def site_reachable(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=SITE_PROBE_TIMEOUT, follow_redirects=True) as client:
            return (await client.get(f"{url}/healthz")).status_code == 200
    except Exception as e:
        print(f"[site] {url} 探测失败: {type(e).__name__}")
        return False


async def select_site_url() -> str:
    urls = configured_site_urls()
    if not urls:
        raise HTTPException(503, "未配置二维码站点地址")
    for url in urls:
        if await site_reachable(url):
            return url
    print(f"[site] 所有站点均不可达，仍按主地址 {urls[0]} 生成二维码")
    return urls[0]


@app.get("/api/manager_qr.png")
async def manager_qr():
    """宿管入口二维码：每次请求重新探测主备站点，手机扫码直达可达的管理页面。"""
    url = await select_site_url()
    import io
    from qrcode import QRCode
    q = QRCode(box_size=8, border=2)
    q.add_data(url)
    buf = io.BytesIO()
    q.make_image(fill_color="#101820", back_color="white").save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/unlock")
async def unlock(req: UnlockRequest):
    return await do_unlock(req.code, req.ts, req.token)


@app.post("/api/lock")
async def manual_lock():
    lock.lock()
    log_event("manual_lock", "")
    return {"status": "locked"}


def _qr_variants(cv2, img):
    """按代价从低到高产出解码候选图；命中即停，所以顺序有意义。
    标签基本居中，故只放大中心区域（整图 2x 在派 3B 上要 1.7s，收益却和中心裁剪重叠）。"""
    yield img
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    yield g
    h, w = g.shape[:2]
    crop = g[h // 8:h * 7 // 8, w // 8:w * 7 // 8]
    yield cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    _, otsu = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    yield otsu
    blur = cv2.GaussianBlur(g, (0, 0), 3)
    yield cv2.addWeighted(g, 1.8, blur, -0.8, 0)   # 未自动对焦时靠锐化救回边缘


def decode_qr_codes(image_path: Path) -> list[str]:
    """识别照片中的标签二维码（物品编码）。

    定焦摄像头贴近就糊，单靠 OpenCV 检测器成功率很低：先用 zxing-cpp 跑一组
    预处理变体（灰度/中心放大/二值化/锐化），再退回 OpenCV 检测器兜底。
    """
    try:
        import cv2
        img = cv2.imread(str(image_path))
        if img is None:
            return []
        codes: list[str] = []
        try:
            import zxingcpp
            for var in _qr_variants(cv2, img):
                for r in zxingcpp.read_barcodes(var):
                    if r.text:
                        codes.append(r.text.strip())
                if codes:
                    break
        except ImportError:
            pass
        if not codes:
            det = cv2.QRCodeDetector()
            for var in (img, cv2.resize(img, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)):
                ok, decoded, _, _ = det.detectAndDecodeMulti(var)
                if ok:
                    codes = [c.strip() for c in decoded if c]
                if codes:
                    break
        # 标签码是 8 位字母数字；画面里若混进别的二维码，优先取像编码的那个
        codes = [c.upper() for c in codes if c]
        codes.sort(key=lambda c: 0 if len(c) == 8 and c.isalnum() else 1)
        return codes
    except Exception as e:
        print(f"[qr] 解码失败: {e}")
        return []


@app.post("/api/capture")
async def capture_and_recognize():
    """拍照 -> 标签二维码解码 + 本地分类建议，返回给触控屏确认页。"""
    photo = await run_in_threadpool(camera.capture)
    return await recognize(photo, "capture")


async def recognize(photo: Path, event: str):
    # zxing 多变体解码 + ONNX 分类在 Pi3 上要几秒，放线程池，别卡死事件循环（预览流会一起停）
    qr_codes, guess = await run_in_threadpool(
        lambda: (decode_qr_codes(photo), classifier.classify(photo)))
    result = {
        "photo": photo.name,
        "qr_codes": qr_codes,
        "guess": guess,
        "categories": CATEGORIES,
    }
    log_event(event, ",".join(result["qr_codes"]),
              f"guess={result['guess']['category']} conf={result['guess']['confidence']}")
    return result


PREVIEW_PORT = 8002
preview_proc = None
preview_task: asyncio.Task | None = None
preview_active = False       # USB 摄像头走 OpenCV 流时用
preview_subscribers: set[asyncio.Queue] = set()


async def _preview_reader():
    """从 rpicam-vid stdout 切分 JPEG 帧（FFD8..FFD9），广播给各网页客户端。"""
    loop = asyncio.get_running_loop()
    buf = b""
    while True:
        chunk = await loop.run_in_executor(None, preview_proc.stdout.read, 65536)
        if not chunk:
            break
        buf += chunk
        while True:
            end = buf.find(b"\xff\xd9")
            if end == -1:
                break
            start = buf.find(b"\xff\xd8")
            if start == -1 or start > end:
                buf = buf[end + 2:]
                continue
            frame = buf[start:end + 2]
            buf = buf[end + 2:]
            for q in list(preview_subscribers):
                if q.qsize() < 2:      # 慢客户端丢旧帧，保证低延迟
                    q.put_nowait(frame)
    preview_subscribers.clear()


async def _usb_preview_reader():
    """USB 摄像头：cv2 读帧（阻塞部分丢线程池），编码 JPEG 后广播。"""
    loop = asyncio.get_running_loop()
    fails = 0
    try:
        while preview_active:
            frame = await loop.run_in_executor(None, camera.read_jpeg)
            if frame is None:
                fails += 1
                if fails >= 20:   # 约 1 秒没帧：静拍路径可能把设备句柄关掉，自动重开
                    fails = 0
                    await loop.run_in_executor(None, camera.open_stream)
                await asyncio.sleep(0.05)
                continue
            fails = 0
            for q in list(preview_subscribers):
                if q.qsize() < 2:
                    q.put_nowait(frame)
    finally:
        preview_subscribers.clear()


async def stop_preview():
    global preview_proc, preview_task, preview_active
    if preview_task:
        preview_task.cancel()
        try:
            await preview_task
        except asyncio.CancelledError:
            pass
        preview_task = None
    if preview_proc and preview_proc.poll() is None:
        preview_proc.terminate()
        for _ in range(30):
            if preview_proc.poll() is not None:
                break
            await asyncio.sleep(0.1)
        else:
            preview_proc.kill()
    preview_proc = None
    preview_active = False
    # 静拍 /api/capture 也会占用同一个 V4L2 句柄，识别到二维码后要无条件释放，开锁瞬间不再吃 USB 供电
    await asyncio.get_running_loop().run_in_executor(None, camera.close_stream)
    preview_subscribers.clear()


@app.post("/api/preview/start")
async def preview_start():
    """启动实时预览：USB 走 OpenCV MJPEG，CSI 走 rpicam-vid。"""
    global preview_proc, preview_task, preview_active
    if camera.mock:
        raise HTTPException(400, "无真实摄像头，不支持实时预览")
    if camera.usb_index is not None:
        if not preview_active:
            loop = asyncio.get_running_loop()
            if not await loop.run_in_executor(None, camera.open_stream):
                raise HTTPException(500, "USB 摄像头打开失败")
            preview_active = True
            preview_task = asyncio.create_task(_usb_preview_reader())
        return {"status": "live", "stream": "/api/preview/stream"}
    if preview_proc is None or preview_proc.poll() is not None:
        preview_proc = subprocess.Popen(
            [camera.vid_bin, "-t", "0", "-n", "--codec", "mjpeg",
             "--width", "1920", "--height", "1080", "--framerate", "12",
             "--quality", "88", "-o", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        await asyncio.sleep(1.0)
        if preview_proc.poll() is not None:
            preview_proc = None
            raise HTTPException(500, "实时流启动失败（摄像头被占用？）")
        preview_task = asyncio.create_task(_preview_reader())
    return {"status": "live", "stream": "/api/preview/stream"}


@app.post("/api/preview/stop")
async def preview_stop():
    await stop_preview()
    return {"status": "stopped"}


@app.get("/api/preview/stream")
async def preview_stream():
    """同源 HTTP MJPEG 流，避免网页 canvas 跨域污染。"""
    if not preview_active and (preview_proc is None or preview_proc.poll() is not None):
        raise HTTPException(404, "预览未启动")
    q: asyncio.Queue = asyncio.Queue(maxsize=3)
    preview_subscribers.add(q)

    async def gen():
        try:
            while preview_active or (preview_proc is not None and preview_proc.poll() is None):
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=5)
                except asyncio.TimeoutError:
                    continue
                yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n")
        finally:
            preview_subscribers.discard(q)

    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")


@app.post("/api/capture_frame")
async def capture_frame(file: UploadFile):
    """接收触控屏从实时视频抓取的当前帧 -> 解码 + 分类。"""
    from camera import CAPTURE_DIR
    if camera.mock:
        raise HTTPException(400, "无真实摄像头")
    data = await file.read()
    if len(data) < 1000 or len(data) > 10 * 1024 * 1024:
        raise HTTPException(400, "帧数据无效")
    CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    photo = CAPTURE_DIR / f"{int(time.time() * 1000)}.jpg"
    photo.write_bytes(data)
    return await recognize(photo, "capture_frame")


@app.get("/photos/{name}")
async def get_photo(name: str):
    from camera import CAPTURE_DIR
    path = (CAPTURE_DIR / name).resolve()
    if not str(path).startswith(str(CAPTURE_DIR.resolve())) or not path.exists():
        raise HTTPException(404, "照片不存在")
    from fastapi.responses import FileResponse
    return FileResponse(path)


class PrintReq(BaseModel):
    code: str
    name: str = ""
    owner_name: str = ""
    room: str = ""
    batch_no: str = ""
    keep_until: str = ""
    seq: int = 0
    total: int = 0


PRINT_PROGRESS = {"current": 0, "total": 0, "done": True}


def _set_print_progress(current: int, total: int, done: bool = False):
    PRINT_PROGRESS.update(current=current, total=total, done=done, at=time.time())


@app.get("/api/print_progress")
def print_progress():
    return PRINT_PROGRESS


async def print_class_labels(code: str, name: str, quantity: int, owner_name: str = "",
                             room: str = "", batch_no="", keep_until: str = "",
                             progress_total: int = 0, progress_start: int = 0) -> str:
    """按件数逐张打印同一编码标签（seq/total 序号），返回打印状态。"""
    q = max(1, int(quantity or 1))
    failed = False
    for k in range(1, q + 1):
        _set_print_progress(progress_start + k, progress_total or q)
        try:
            out = await run_in_threadpool(
                printer.print_label, code, name, owner_name=owner_name, room=room,
                batch_no=str(batch_no or ""), keep_until=keep_until,
                seq=k, total=q)
            log_event("print_label", code, f"{out.name} {k}/{q}")
        except Exception as e:
            failed = True
            log_event("print_fail", code, f"{k}/{q} {e}")
    if failed:
        return "failed"
    return "printed" if (printer.dev or printer.cups) else "rendered_only"


@app.post("/api/print")
async def print_label(req: PrintReq):
    """方案B/登记调用：按 seq/total 打印一张标签；无打印机时生成 PNG。"""
    out = await run_in_threadpool(printer.print_label, req.code, req.name,
                                  owner_name=req.owner_name, room=req.room,
                                  batch_no=req.batch_no, keep_until=req.keep_until,
                                  seq=req.seq, total=req.total)
    log_event("print_label", req.code, out.name)
    return {"status": "printed" if (printer.dev or printer.cups) else "rendered_only", "file": out.name}


class ItemRecord(BaseModel):
    code: str          # 标签编码（可为空，后续人工补贴）
    name: str          # 物品名（人工确认）
    category: str      # 人工确认后的分类
    guess_category: str = ""  # 机器建议，留档用于后续微调
    photo: str = ""


@app.post("/api/items")
async def save_item(rec: ItemRecord):
    """触控屏确认后保存入库记录。"""
    ITEMS_FILE.parent.mkdir(exist_ok=True)
    entry = rec.model_dump() | {"at": time.strftime("%Y-%m-%d %H:%M:%S")}
    with ITEMS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    corrected = rec.category != rec.guess_category and rec.guess_category != ""
    log_event("item_saved", rec.code,
              f"{rec.name}/{rec.category}" + ("/已修正" if corrected else ""))
    return {"status": "saved", "corrected": corrected}


@app.get("/kiosk")
async def kiosk_page():
    from fastapi.responses import FileResponse
    return FileResponse(BASE_DIR / "static" / "kiosk.html",
                        headers={"Cache-Control": "no-store"})   # 防 chromium 用旧缓存页


class UnlockCodeReq(BaseModel):
    code: str


@app.get("/api/net_status")
def net_status():
    """触控屏用：后端是否可达 + 断网期间本地待同步的登记条数。"""
    return {"online": net_online(), "last_ok": NET["last_ok"], "error": NET["last_err"],
            "pending": len(offline_pending())}


class StoreItemReq(BaseModel):
    name: str
    category: str = "其他"
    quantity: int = 1


def _parse_store_entries(items, name: str, category: str, quantity: int,
                         max_qty: int = MAX_QTY_PER_CLASS):
    entries = []
    if items is not None:
        if not (1 <= len(items) <= MAX_BATCH_CLASSES):
            raise HTTPException(400, f"一次可登记 1~{MAX_BATCH_CLASSES} 类物品")
        for idx, it in enumerate(items, 1):
            nm = (it.name or "").strip()
            if not nm:
                raise HTTPException(400, f"第 {idx} 类物品名称不能为空")
            q = int(it.quantity or 0)
            if not (1 <= q <= max_qty):
                raise HTTPException(400, f"每类可登记 1~{max_qty} 件")
            entries.append({"name": nm, "quantity": q,
                            "category": (it.category or "").strip() or "其他"})
    else:
        nm = (name or "").strip()
        if not nm:
            raise HTTPException(400, "请填写物品名称")
        q = int(quantity or 0)
        if not (1 <= q <= max_qty):
            raise HTTPException(400, f"每类可登记 1~{max_qty} 件")
        entries.append({"name": nm, "quantity": q,
                        "category": (category or "").strip() or "其他"})
    return entries


class OfflineItemReq(BaseModel):
    items: list[StoreItemReq] | None = None
    name: str = ""
    category: str = "其他"
    quantity: int = 1


@app.post("/api/offline_item")
async def offline_item(req: OfflineItemReq):
    """断网存入第 1 步：本机生成编码 + 按类逐张打印标签（不开锁），
    贴好标签扫任意一张二维码/输 8 位编码后 /api/confirm_store 整批确认并开锁。"""
    entries = _parse_store_entries(req.items, req.name, req.category, req.quantity)
    gid = uuid.uuid4().hex[:12]
    today = date.today()
    keep = keep_until(today)
    bno = batch_no(today)
    total_labels = sum(e["quantity"] for e in entries)
    used_codes: set = set()
    new_records, out_items = [], []
    progress = 0
    try:
        for e in entries:
            code = new_offline_code(used_codes)
            used_codes.add(code)
            q = e["quantity"]
            print_status = await print_class_labels(
                code, e["name"], q, batch_no=bno, keep_until=keep,
                progress_total=total_labels, progress_start=progress)
            progress += q
            new_records.append({
                "code": code, "name": e["name"], "category": e["category"],
                "keep_until": keep, "quantity": q, "stored_quantity": q,
                "group_id": gid,
                "fridge_id": CFG["backend"]["fridge_id"],
                "stored_at": today.isoformat(), "batch_no": bno,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "synced": False, "confirmed": False})
            out_items.append({
                "code": code, "name": e["name"], "category": e["category"],
                "quantity": q, "stored_quantity": q, "total": q, "keep_until": keep,
                "batch_no": bno, "group_id": gid, "print": print_status})
            remember_awaiting(code, name=e["name"], batch_no=bno, keep_until=keep,
                              offline=True, group_id=gid)
            log_event("offline_item", code,
                      f"{e['name']}/{e['category']} ×{q} 断网登记待扫码")
    finally:
        _set_print_progress(total_labels, total_labels, done=True)
    items = load_offline_items() + new_records
    save_offline_items(items)
    statuses = [x.get("print") for x in out_items]
    overall = ("failed" if "failed" in statuses else
               "printed" if "printed" in statuses else "rendered_only")
    resp = {"status": "awaiting_scan", "offline": True, "group_id": gid,
            "items": out_items, "batch_no": bno, "keep_until": keep,
            "print": overall,
            "queued": len([i for i in items if not i.get("synced")])}
    if out_items:
        first = out_items[0]
        resp.update({"code": first["code"], "name": first["name"],
                     "quantity": first["quantity"]})
    return resp


@app.post("/api/unlock_code")
async def unlock_code(req: UnlockCodeReq):
    """触控屏凭标签编码开锁（存入/取出通用）：交给后端校验后走轮询链路执行。"""
    base = CFG["backend"]["base_url"].rstrip("/")
    if not base:
        raise HTTPException(503, "未配置后端，无法校验标签")
    code = req.code.strip()
    if not code:
        raise HTTPException(400, "请输入标签编码")
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.post(f"{base}/api/v1/kiosk/unlock", json={"code": code},
                                  headers={"X-Pi-Secret": CFG["security"]["secret"]})
    except httpx.HTTPError:
        raise HTTPException(503, "当前离线：取物开锁需要联网，可长按实体应急按键开门")
    if r.status_code != 200:
        try:
            detail = r.json().get("detail") or f"HTTP {r.status_code}"
        except Exception:
            detail = f"HTTP {r.status_code}"
        raise HTTPException(r.status_code if r.status_code in (400, 404) else 502, detail)
    d = r.json()
    log_event("kiosk_unlock", code, f"requested name={d.get('name')}")
    return {"status": "sent", "code": code, "name": d.get("name", "")}


def _backend_url(path: str = "") -> str:
    base = CFG["backend"]["base_url"].rstrip("/")
    if not base:
        raise HTTPException(503, "未配置后端")
    return base + path


@app.post("/api/login_start")
async def login_start():
    """屏幕出登录码：Pi 探测主备站点后让后端按该站点生成二维码。"""
    base = _backend_url()
    site = await select_site_url()
    async with httpx.AsyncClient(timeout=6) as client:
        r = await client.post(f"{base}/api/v1/kiosk/login/start", json={"site_url": site},
                              headers={"X-Pi-Secret": CFG["security"]["secret"]})
    if r.status_code != 200:
        raise HTTPException(502, "登录服务不可用")
    d = r.json()
    d["site_url"] = site
    d["qr_url"] = f"{base}/api/v1/kiosk/login/qr?ticket={d['ticket']}"
    return d


@app.get("/api/login_status")
async def login_status(ticket: str):
    base = _backend_url()
    async with httpx.AsyncClient(timeout=5) as client:
        r = await client.get(f"{base}/api/v1/kiosk/login/status", params={"ticket": ticket})
    return r.json() if r.status_code == 200 else {"status": "expired"}


@app.get("/api/my_items")
async def my_items(ticket: str):
    base = _backend_url()
    async with httpx.AsyncClient(timeout=5) as client:
        r = await client.get(f"{base}/api/v1/kiosk/my-items", params={"login_ticket": ticket})
    if r.status_code != 200:
        raise HTTPException(r.status_code, r.json().get("detail", "获取失败"))
    return r.json()


class RegisterItemReq(BaseModel):
    items: list[StoreItemReq] | None = None
    name: str = ""
    category: str = "其他"
    quantity: int = 1
    login_ticket: str = ""


@app.post("/api/register_item")
async def register_item(req: RegisterItemReq):
    """触控屏登记第 1 步：后端建批量待入库台账 + 按类逐张打印标签（不开锁）。
    贴好标签扫任意一张/输码后 /api/confirm_store 整批入库并只开锁一次。"""
    base = CFG["backend"]["base_url"].rstrip("/")
    if not base:
        raise HTTPException(503, "未配置后端，无法登记")
    entries = _parse_store_entries(req.items, req.name, req.category, req.quantity)
    gid = uuid.uuid4().hex[:12]
    payload = {
        "items": [{"name": e["name"], "category": e["category"],
                   "quantity": e["quantity"]} for e in entries],
        "fridge_id": CFG["backend"]["fridge_id"],
        "login_ticket": req.login_ticket,
        "group_id": gid,
    }
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(f"{base}/api/v1/kiosk/items/batch", json=payload,
                                  headers={"X-Pi-Secret": CFG["security"]["secret"]})
    except httpx.HTTPError:
        raise HTTPException(503, "网络中断，登记未完成：请重试，或返回主页改走离线存入")
    if r.status_code != 200:
        try:
            detail = r.json().get("detail") or f"HTTP {r.status_code}"
        except Exception:
            detail = f"HTTP {r.status_code}"
        raise HTTPException(r.status_code if r.status_code < 500 else 502, detail)
    d = r.json()
    d["offline"] = False
    gid = d.get("group_id") or gid
    d["group_id"] = gid
    items = d.get("items") or []
    owner_name = d.get("owner_name", "")
    room = d.get("room", "")
    total_labels = sum(int(it.get("quantity") or 1) for it in items)
    progress = 0
    try:
        for it in items:
            q = int(it.get("quantity") or 1)
            it["quantity"] = q
            it["total"] = q
            print_status = await print_class_labels(
                it["code"], it.get("name") or "", q,
                owner_name=owner_name, room=room,
                batch_no=it.get("batch_no") or d.get("batch_no") or "",
                keep_until=it.get("keep_until") or d.get("keep_until") or "",
                progress_total=total_labels, progress_start=progress)
            progress += q
            it["print"] = print_status
            remember_awaiting(it["code"], name=it.get("name", ""),
                              batch_no=it.get("batch_no") or d.get("batch_no"),
                              keep_until=it.get("keep_until") or d.get("keep_until", ""),
                              offline=False, group_id=gid)
    finally:
        _set_print_progress(total_labels, total_labels, done=True)
    statuses = [it.get("print") for it in items]
    overall = ("failed" if "failed" in statuses else
               "printed" if "printed" in statuses else "rendered_only")
    d["items"] = items
    d["print"] = overall
    if items:
        first = items[0]
        d.setdefault("code", first.get("code"))
        d["name"] = first.get("name", "")
        d["quantity"] = first.get("quantity", 1)
        d["batch_no"] = first.get("batch_no", d.get("batch_no"))
        d["keep_until"] = first.get("keep_until", d.get("keep_until", ""))
    return d


class ConfirmStoreReq(BaseModel):
    code: str


@app.post("/api/confirm_store")
async def confirm_store(req: ConfirmStoreReq):
    """登记第 2 步：扫本批任意一张标签二维码 / 输 8 位编码 -> 整批入库并只开锁一次。"""
    code = req.code.strip().upper()
    if not code:
        raise HTTPException(400, "请扫描或输入标签上的 8 位编码")
    all_local = load_offline_items()
    local_rec = next((i for i in all_local if i.get("code") == code), None)
    if local_rec and local_rec.get("confirmed", True):
        gid = (local_rec.get("group_id") or "").strip()
        return {"ok": True, "already": True, "offline": True, "code": code,
                "name": local_rec.get("name", ""), "status": "pending_claim",
                "batch_no": local_rec.get("batch_no"),
                "keep_until": local_rec.get("keep_until", ""),
                "group_id": gid, "count": 0}
    # 断网登记：不依赖后端，本机直接开锁一次并整批标记已确认，联网后补录进待认领区
    off = (local_rec if local_rec and not local_rec.get("synced")
           and not local_rec.get("confirmed", True) else None)
    if off:
        was_locked = lock.is_locked
        lock.unlock()
        mark_unlocked(code)
        log_event("offline_unlock", code, "first" if was_locked else "again")
        gid = (off.get("group_id") or "").strip()
        items = load_offline_items()
        if gid:
            targets = [i for i in items
                       if (i.get("group_id") or "").strip() == gid
                       and not i.get("synced")
                       and not i.get("confirmed", True)]
            if not any(i.get("code") == code for i in targets):
                targets.append(off)
        else:
            targets = [off]
        target_codes = {i.get("code") for i in targets}
        now_s = time.strftime("%Y-%m-%d %H:%M:%S")
        for i in items:
            if i.get("code") in target_codes and not i.get("synced"):
                i["confirmed"] = True
                i["confirmed_at"] = now_s
        save_offline_items(items)
        for c in target_codes:
            AWAITING.pop(c, None)
        log_event("offline_confirm", code,
                  f"{off.get('name', '')} 扫码确认入库"
                  + (f"（同批 {len(targets)} 类）" if len(targets) > 1 else ""))
        return {"ok": True, "offline": True, "code": code,
                "name": off.get("name", ""), "status": "pending_claim",
                "batch_no": off.get("batch_no"), "keep_until": off.get("keep_until", ""),
                "group_id": gid, "count": len(targets),
                "group": [{"code": i.get("code"), "name": i.get("name", ""),
                           "quantity": i.get("quantity", 1)} for i in targets]}
    base = CFG["backend"]["base_url"].rstrip("/")
    if not base:
        raise HTTPException(503, "未配置后端，无法确认入库")
    local_info = awaiting_info(code) or {}
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(f"{base}/api/v1/kiosk/items/{code}/confirm-store",
                                  json={}, headers={"X-Pi-Secret": CFG["security"]["secret"]})
    except httpx.HTTPError:
        raise HTTPException(503, "网络中断：确认入库需要联网，请重试")
    if r.status_code != 200:
        try:
            detail = r.json().get("detail") or f"HTTP {r.status_code}"
        except Exception:
            detail = f"HTTP {r.status_code}"
        raise HTTPException(r.status_code if r.status_code < 500 else 502, detail)
    d = r.json()
    clear_codes = {code}
    for g in d.get("group") or []:
        if g.get("code"):
            clear_codes.add(g["code"])
    gid = d.get("group_id") or local_info.get("group_id") or ""
    if gid:
        for k, v in list(AWAITING.items()):
            if v.get("group_id") == gid:
                clear_codes.add(k)
    for k in clear_codes:
        AWAITING.pop(k, None)
    log_event("confirm_store", code,
              f"{d.get('name', '')} 扫码入库"
              + (f"（同批 {d.get('count')} 类）" if (d.get("count") or 0) > 1 else ""))
    return d


class CancelStoreReq(BaseModel):
    code: str


@app.post("/api/cancel_store")
async def cancel_store(req: CancelStoreReq):
    """触控屏按本批品类/件数动态计时未识别到标签 / 手动返回：作废本批待入库登记。
    离线登记不取消（记录留在本机，仍可扫码确认）；仅 awaiting_scan 可作废。"""
    code = req.code.strip().upper()
    if not code:
        raise HTTPException(400, "缺少标签编码")
    base = CFG["backend"]["base_url"].rstrip("/")
    if not base:
        raise HTTPException(503, "未配置后端，无法取消登记")
    local_info = awaiting_info(code) or {}
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(f"{base}/api/v1/kiosk/items/{code}/cancel-store",
                                  json={}, headers={"X-Pi-Secret": CFG["security"]["secret"]})
    except httpx.HTTPError:
        raise HTTPException(503, "网络中断：取消登记未完成，云端将在 5 分钟后自动作废")
    if r.status_code != 200:
        try:
            detail = r.json().get("detail") or f"HTTP {r.status_code}"
        except Exception:
            detail = f"HTTP {r.status_code}"
        raise HTTPException(r.status_code if r.status_code < 500 else 502, detail)
    d = r.json()
    clear_codes = {code}
    gid = d.get("group_id") or local_info.get("group_id") or ""
    if gid:
        for k, v in list(AWAITING.items()):
            if v.get("group_id") == gid:
                clear_codes.add(k)
    for k in clear_codes:
        AWAITING.pop(k, None)
    log_event("cancel_store", code, "扫码超时，作废待入库登记")
    return d


class TakeoutConfirmReq(BaseModel):
    code: str
    taken: bool
    take_qty: int = 1                 # 0=全部取走
    take_token: str = ""              # 同一开锁指令幂等令牌


@app.post("/api/takeout_confirm")
async def takeout_confirm(req: TakeoutConfirmReq):
    """取出确认页：默认取 1 件 / 全部取走 / 继续存放不扣件。"""
    base = _backend_url()
    async with httpx.AsyncClient(timeout=6) as client:
        r = await client.post(f"{base}/api/v1/kiosk/takeout-done",
                              json={"code": req.code, "taken": req.taken,
                                    "take_qty": req.take_qty,
                                    "take_token": req.take_token},
                              headers={"X-Pi-Secret": CFG["security"]["secret"]})
    if r.status_code != 200:
        try:
            detail = r.json().get("detail") or f"HTTP {r.status_code}"
        except Exception:
            detail = f"HTTP {r.status_code}"
        raise HTTPException(r.status_code if r.status_code < 500 else 502, detail)
    d = r.json()
    return d


# ---------- 满柜上锁 / 排队 / 呼叫宿管（转发后端；断网只读回退） ----------
def _pi_headers() -> dict:
    return {"X-Pi-Secret": CFG["security"]["secret"]}


@app.get("/api/fridge_state")
async def fridge_state():
    """触控屏：冰箱是否上锁、默认存放天数、当天批次编号。"""
    base = CFG["backend"]["base_url"].rstrip("/")
    fallback = {"fridge_id": CFG["backend"]["fridge_id"], "locked": False,
                "storage_days": OFFLINE_STORAGE_DAYS, "batch_no": batch_no(date.today()),
                "today": date.today().isoformat(), "offline": True,
                "quota": 5, "quota_per_class": 8}
    if not base:
        return fallback
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{base}/api/v1/kiosk/state",
                                 params={"fridge_id": CFG["backend"]["fridge_id"]},
                                 headers=_pi_headers())
        if r.status_code != 200:
            return fallback
        d = r.json()
        d["offline"] = False
        return d
    except httpx.HTTPError:
        return fallback


class QueueJoinReq(BaseModel):
    login_ticket: str = ""
    name: str
    category: str = "其他"
    quantity: int = 1


@app.post("/api/queue_join")
async def queue_join(req: QueueJoinReq):
    """满柜排队：只登记名字/类别，不打印标签、不建台账、不开锁。"""
    base = _backend_url()
    payload = req.model_dump() | {"fridge_id": CFG["backend"]["fridge_id"]}
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.post(f"{base}/api/v1/kiosk/queue", json=payload,
                                  headers=_pi_headers())
    except httpx.HTTPError:
        raise HTTPException(503, "排队登记需要联网，请稍后再试")
    if r.status_code != 200:
        try:
            detail = r.json().get("detail") or f"HTTP {r.status_code}"
        except Exception:
            detail = f"HTTP {r.status_code}"
        raise HTTPException(r.status_code if r.status_code < 500 else 502, detail)
    d = r.json()
    log_event("queue_join", "", f"{req.name} 第{d.get('position')}位")
    return d


@app.get("/api/my_queue")
async def my_queue(login_ticket: str):
    base = CFG["backend"]["base_url"].rstrip("/")
    if not base or not login_ticket:
        return {"queue": None, "locked": False, "offline": True}
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{base}/api/v1/kiosk/my-queue",
                                 params={"login_ticket": login_ticket,
                                         "fridge_id": CFG["backend"]["fridge_id"]})
        if r.status_code != 200:
            return {"queue": None, "locked": False, "offline": True}
        return r.json()
    except httpx.HTTPError:
        return {"queue": None, "locked": False, "offline": True}


class QueueCancelReq(BaseModel):
    login_ticket: str = ""


@app.post("/api/queue_cancel")
async def queue_cancel(req: QueueCancelReq):
    base = _backend_url()
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.post(f"{base}/api/v1/kiosk/queue/cancel", json=req.model_dump(),
                                  headers=_pi_headers())
    except httpx.HTTPError:
        raise HTTPException(503, "取消排队需要联网，请稍后再试")
    if r.status_code != 200:
        raise HTTPException(502, "取消失败，请稍后再试")
    return r.json()


class CallReq(BaseModel):
    kind: str            # unlock | full | supply
    note: str = ""


@app.post("/api/call")
async def call_manager(req: CallReq):
    """匿名呼叫宿管：只上报冰箱与种类，不带任何身份信息。"""
    if req.kind not in ("unlock", "full", "supply"):
        raise HTTPException(400, "未知呼叫类型")
    base = _backend_url()
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.post(f"{base}/api/v1/kiosk/call",
                                  json={"fridge_id": CFG["backend"]["fridge_id"],
                                        "kind": req.kind, "note": req.note},
                                  headers=_pi_headers())
    except httpx.HTTPError:
        raise HTTPException(503, "呼叫宿管需要联网，请稍后再试")
    if r.status_code != 200:
        raise HTTPException(502, "呼叫失败，请稍后再试")
    log_event("call_manager", "", req.kind)
    return r.json()


@app.get("/api/last_unlock")
def read_last_unlock():
    return last_unlock


@app.get("/api/door_status")
def read_door_status():
    """触控屏用：是否有反馈线、当前是否上锁、最近一次开锁时刻、是否已完成一次开合门。"""
    return {"has_feedback": lock.has_feedback, "is_locked": lock.is_locked,
            "unlocked_at": door_watch["unlocked_at"], "cycle_done": door_watch["cycle_done"],
            "saw_open": door_watch["saw_open"]}


if __name__ == "__main__":
    uvicorn.run(app, host=CFG["server"]["host"], port=CFG["server"]["port"])
