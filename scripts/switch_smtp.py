"""交互式切换发信邮箱（默认 QQ 邮箱）。先备份 app.env，登录+试发成功后才会写回。

在 NAS 上运行（容器内）：
    sudo docker exec -it fridge /opt/fridge-venv/bin/python /app/switch_smtp.py

只打印授权码的 sha256 前 12 位，不打印授权码本身。
"""
import getpass
import hashlib
import os
import re
import shutil
import smtplib
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

ENV_CANDIDATES = [Path("/app/server/app.env"), Path("/volume2/docker/fridge/server/app.env")]
KEYS = ["SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM"]
HOST, PORT = "smtp.qq.com", 465


def die(msg: str) -> None:
    print(msg)
    sys.exit(1)


def pick_env() -> Path:
    for p in ENV_CANDIDATES:
        if p.exists():
            return p
    die("找不到 app.env；可用第一个参数指定路径")


def read_env(path: Path):
    lines = path.read_text(encoding="utf-8").splitlines()
    vals = {}
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            vals[k] = v
    return lines, vals


def ask(prompt: str, default: str = "") -> str:
    try:
        return input(prompt).strip() or default
    except EOFError:
        die("需要交互终端，请用 sudo docker exec -it 运行")


def ask_secret(prompt: str) -> str:
    try:
        return getpass.getpass(prompt).strip()
    except EOFError:
        die("需要交互终端，请用 sudo docker exec -it 运行")


def restart_server(in_container: bool) -> None:
    if in_container:
        subprocess.run(["supervisorctl", "restart", "fridge-server"], check=False)
    else:
        subprocess.run(["sudo", "docker", "exec", "fridge", "supervisorctl", "restart", "fridge-server"], check=False)
    for _ in range(30):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8001/healthz", timeout=2) as r:
                if r.status == 200:
                    print("healthz OK")
                    return
        except Exception:
            time.sleep(0.5)
    print("healthz 未就绪，请查看日志：supervisorctl tail -f fridge-server")


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else pick_env()
    in_container = str(path).startswith("/app/")
    lines, vals = read_env(path)

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.bak-{ts}")
    shutil.copy2(path, bak)
    os.chmod(bak, 0o600)

    old_hash = hashlib.sha256(vals.get("SMTP_PASSWORD", "").encode()).hexdigest()[:12]
    print(f"配置文件: {path}")
    print(f"已备份  : {bak}")
    print(f"当前配置: {vals.get('SMTP_USER', '') or '(空)'} @ {vals.get('SMTP_HOST', '') or '(空)'}:{vals.get('SMTP_PORT', '') or '(空)'}")
    print(f"旧授权码 sha256[:12] = {old_hash}")
    print()

    email = ask("QQ 邮箱地址: ")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        die("邮箱格式不对，未做任何修改")
    code1 = ask_secret("QQ 邮箱 SMTP 授权码（输入不回显）: ")
    code2 = ask_secret("再输一次确认: ")
    if not code1:
        die("授权码为空，未做任何修改")
    if code1 != code2:
        die("两次输入不一致，未做任何修改")
    code_hash = hashlib.sha256(code1.encode()).hexdigest()[:12]
    print(f"新授权码 sha256[:12] = {code_hash}" + ("" if len(code1) == 16 else f"（注意：长度为 {len(code1)}，QQ 授权码通常 16 位）"))

    print("正在测试 SMTP 登录...")
    try:
        s = smtplib.SMTP_SSL(HOST, PORT, timeout=20)
        s.login(email, code1)
    except smtplib.SMTPAuthenticationError as e:
        die(f"SMTP 登录失败（535 多为授权码错误或未开启 SMTP 服务）: {e}")
    except Exception as e:
        die(f"SMTP 连接失败: {type(e).__name__} {e}")
    print("登录成功，试发一封到本邮箱...")
    msg = EmailMessage()
    msg["Subject"] = "寝室冰箱管理 - 发信测试"
    msg["From"] = f"寝室冰箱管理 <{email}>"
    msg["To"] = email
    msg.set_content("这是一封来自冰箱后端的发信测试邮件，收到即表示 SMTP 配置可用。")
    try:
        s.sendmail(email, [email], msg.as_string())
        print(f"试发成功 -> {email}（请到收件箱确认）")
    except Exception as e:
        die(f"登录成功但发信失败: {type(e).__name__} {e}")
    finally:
        try:
            s.quit()
        except Exception:
            pass

    new = {
        "SMTP_HOST": HOST,
        "SMTP_PORT": str(PORT),
        "SMTP_USER": email,
        "SMTP_PASSWORD": code1,
        "SMTP_FROM": f"寝室冰箱管理 <{email}>",
    }
    out, seen = [], set()
    for line in lines:
        s_line = line.strip()
        if s_line and not s_line.startswith("#") and "=" in line:
            k = line.split("=", 1)[0].strip()
            if k in new:
                out.append(f"{k}={new[k]}")
                seen.add(k)
                continue
        out.append(line)
    for k in KEYS:
        if k not in seen:
            out.append(f"{k}={new[k]}")

    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    st = path.stat()
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except PermissionError:
        pass
    os.replace(tmp, path)
    print(f"已写入 {path}（其余配置未动）")

    if ask("立即重启 fridge-server 使配置生效？[Y/n]: ", "y").lower() != "n":
        restart_server(in_container)
        print("完成。可用 email/send-code 接口真实发一封验证。")


if __name__ == "__main__":
    main()
