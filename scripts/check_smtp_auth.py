"""从本机验证邮箱账号/授权码：SMTP 登录、IMAP 登录，成功后再发一封测试邮件。

用法: python scripts/check_smtp_auth.py [--email fridge_mail@126.com] [--to 目标邮箱]
不打印授权码，只打印哈希前 12 位，便于和 NAS 上的值比对。
"""
import argparse
import getpass
import hashlib
import imaplib
import smtplib
from email.message import EmailMessage


def ask(prompt: str, secret: bool = False) -> str:
    try:
        value = (getpass.getpass(prompt) if secret else input(prompt)).strip()
    except EOFError:
        print("(no TTY, falling back to plain input)")
        value = input(prompt).strip()
    return value


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", default="fridge_mail@126.com", help="SMTP/IMAP username")
    ap.add_argument("--to", default="hhc2163178714@163.com", help="test mail recipient")
    ap.add_argument("--smtp-host", default="smtp.126.com")
    ap.add_argument("--imap-host", default="imap.126.com")
    ap.add_argument("--no-send", action="store_true", help="login only, do not send mail")
    args = ap.parse_args()

    user = ask(f"email [{args.email}]: ") or args.email
    pw = ask("authorization code (hidden): ", secret=True)
    if not pw:
        print("empty code, abort")
        return
    print("sha256[:12]:", hashlib.sha256(pw.encode()).hexdigest()[:12],
          "(NAS current: bc63203ae66b)")

    names = list(dict.fromkeys([user, user.split("@")[0]]))

    for u in names:
        try:
            with smtplib.SMTP_SSL(args.smtp_host, 465, timeout=15) as s:
                s.login(u, pw)
                print(f"SMTP OK user={u}")
                if not args.no_send:
                    msg = EmailMessage()
                    msg["Subject"] = "fridge mail test"
                    msg["From"] = u
                    msg["To"] = args.to
                    msg.set_content("SMTP auth works from this machine.")
                    s.sendmail(u, [args.to], msg.as_string())
                    print(f"SENT to {args.to}")
        except Exception as e:
            print(f"SMTP FAIL user={u} {type(e).__name__} {str(e)[:120]}")

        try:
            im = imaplib.IMAP4_SSL(args.imap_host, 993, timeout=15)
            print(f"IMAP {im.login(u, pw)[0]} user={u}")
            im.logout()
        except Exception as e:
            print(f"IMAP FAIL user={u} {type(e).__name__} {str(e)[:120]}")


if __name__ == "__main__":
    main()
