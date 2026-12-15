import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

DATA_DIR = Path(os.environ.get("FRIDGE_DATA_DIR") or
                (Path(__file__).resolve().parent / "data"))
DB_PATH = DATA_DIR / "fridge.db"

# 微信云托管内置 MySQL：控制台开启后注入 MYSQL_ADDRESS 等变量，命中即用 MySQL；
# 本地/树莓派无这些变量时保持 SQLite。
USING_MYSQL = bool(os.environ.get("MYSQL_ADDRESS"))
MYSQL_DB = os.environ.get("MYSQL_DATABASE") or "fridge_pi"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  openid TEXT UNIQUE NOT NULL,
  name TEXT DEFAULT '',
  room TEXT DEFAULT '',
  phone TEXT DEFAULT '',
  role TEXT NOT NULL DEFAULT 'student',   -- student | manager | admin
  web_username TEXT,                      -- 网站显示名（学生=真实姓名，可重名；NULL=未开通）
  password_hash TEXT DEFAULT '',          -- pbkdf2$salt$hash
  must_change_password INTEGER DEFAULT 0,
  email TEXT,                         -- 任意邮箱；自助流程在业务层保证唯一
  student_id TEXT UNIQUE,                 -- 学号：注册必填，学生登录凭据
  email_verified INTEGER DEFAULT 0,
  quota INTEGER NOT NULL DEFAULT 5,       -- 最多存放类数
  quota_per_class INTEGER NOT NULL DEFAULT 8, -- 每类最多存放件数
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
CREATE TABLE IF NOT EXISTS email_codes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT NOT NULL,
  code_hash TEXT NOT NULL,
  purpose TEXT NOT NULL,                  -- register | bind | reset
  expires_at TEXT NOT NULL,
  used INTEGER DEFAULT 0,
  attempts INTEGER DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT UNIQUE NOT NULL,
  user_id INTEGER NOT NULL REFERENCES users(id),
  fridge_id TEXT NOT NULL,
  name TEXT NOT NULL,
  category TEXT DEFAULT '',
  quantity INTEGER DEFAULT 1,                 -- 剩余件数
  stored_quantity INTEGER DEFAULT 1,           -- 原始存入件数
  last_take_token TEXT DEFAULT '',              -- 取出确认幂等令牌
  group_id TEXT DEFAULT '',                -- 同一次多类登记的批次分组
  expire_at TEXT NOT NULL,                 -- 存放至（原到期日，语义已改）YYYY-MM-DD
  status TEXT DEFAULT 'active',            -- awaiting_scan | active | pending_claim | taken_out | removed | cancelled
  stored_at TEXT,                          -- 存放日期 YYYY-MM-DD（批次编号与超期按它算）
  batch_no INTEGER,                        -- 批次编号 1-8 / 11-18（按日期，16 天一轮）
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS unlock_commands(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id INTEGER NOT NULL REFERENCES items(id),
  fridge_id TEXT NOT NULL,
  code TEXT NOT NULL,
  ts INTEGER NOT NULL,
  token TEXT NOT NULL,
  status TEXT DEFAULT 'pending',           -- pending | dispatched | unlocked | rejected | expired
  result_reason TEXT DEFAULT '',
  created_at TEXT DEFAULT (datetime('now','localtime')),
  acked_at TEXT
);
CREATE TABLE IF NOT EXISTS reminders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id INTEGER, user_id INTEGER, actor_id INTEGER,
  channel TEXT DEFAULT 'subscribe',
  status TEXT DEFAULT 'sent',              -- sent | failed | skipped
  detail TEXT DEFAULT '',
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS pi_nodes(
  fridge_id TEXT PRIMARY KEY,
  is_locked INTEGER, mock INTEGER, version TEXT,
  payload TEXT, last_seen TEXT
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT, actor TEXT, detail TEXT,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS buildings(
  name TEXT PRIMARY KEY,                 -- 楼宇名（学生选择、宿管筛选用）
  fridge_id TEXT NOT NULL                -- 该楼冰箱=树莓派设备，物品/容量按此归属
);
CREATE TABLE IF NOT EXISTS photos(
  name TEXT PRIMARY KEY,                 -- 盘点/清理照片：云托管容器文件系统发布即清空，必须落库
  data BLOB NOT NULL,
  created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  fridge_id TEXT NOT NULL,
  kind TEXT NOT NULL,                    -- unlock | full | supply
  status TEXT DEFAULT 'open',            -- open | done
  note TEXT DEFAULT '',
  created_at TEXT DEFAULT (datetime('now','localtime')),
  handled_at TEXT,
  handled_by TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS queue(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  fridge_id TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  item_name TEXT NOT NULL,
  category TEXT DEFAULT '',
  quantity INTEGER DEFAULT 1,
  status TEXT DEFAULT 'waiting',         -- waiting | notified | fulfilled | cancelled | expired
  created_at TEXT DEFAULT (datetime('now','localtime')),
  notified_at TEXT,
  fulfilled_item_id INTEGER
);
"""

# 与 SQLite 版一一对应；时间列用 DATETIME 保持 NOW() 默认值语义；
# 不建外键（迁移时按表序插入即可，避免约束顺序问题）。
SCHEMA_MYSQL = """
CREATE TABLE IF NOT EXISTS users(
  id INT PRIMARY KEY AUTO_INCREMENT,
  openid VARCHAR(64) NOT NULL UNIQUE,
  name VARCHAR(64) DEFAULT '',
  room VARCHAR(64) DEFAULT '',
  phone VARCHAR(32) DEFAULT '',
  role VARCHAR(16) NOT NULL DEFAULT 'student',
  web_username VARCHAR(64),
  password_hash VARCHAR(255) DEFAULT '',
  must_change_password TINYINT DEFAULT 0,
  email VARCHAR(128),
  student_id VARCHAR(32) UNIQUE,
  email_verified TINYINT DEFAULT 0,
  quota INT NOT NULL DEFAULT 5,
  quota_per_class INT NOT NULL DEFAULT 8,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_users_email (email)
);
CREATE TABLE IF NOT EXISTS email_codes(
  id INT PRIMARY KEY AUTO_INCREMENT,
  email VARCHAR(128) NOT NULL,
  code_hash VARCHAR(255) NOT NULL,
  purpose VARCHAR(16) NOT NULL,
  expires_at DATETIME NOT NULL,
  used TINYINT DEFAULT 0,
  attempts INT DEFAULT 0,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS items(
  id INT PRIMARY KEY AUTO_INCREMENT,
  code VARCHAR(16) NOT NULL UNIQUE,
  user_id INT NOT NULL,
  fridge_id VARCHAR(64) NOT NULL,
  name VARCHAR(128) NOT NULL,
  category VARCHAR(64) DEFAULT '',
  quantity INT DEFAULT 1,
  stored_quantity INT DEFAULT 1,
  last_take_token VARCHAR(64) DEFAULT '',
  group_id VARCHAR(32) DEFAULT '',
  expire_at VARCHAR(16) NOT NULL,
  status VARCHAR(16) DEFAULT 'active',
  volume_ml INT,
  stored_at VARCHAR(16),
  batch_no INT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS unlock_commands(
  id INT PRIMARY KEY AUTO_INCREMENT,
  item_id INT NOT NULL,
  fridge_id VARCHAR(64) NOT NULL,
  code VARCHAR(16) NOT NULL,
  ts BIGINT NOT NULL,
  token VARCHAR(128) NOT NULL,
  status VARCHAR(16) DEFAULT 'pending',
  result_reason VARCHAR(255) DEFAULT '',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  acked_at DATETIME
);
CREATE TABLE IF NOT EXISTS reminders(
  id INT PRIMARY KEY AUTO_INCREMENT,
  item_id INT, user_id INT, actor_id INT,
  channel VARCHAR(16) DEFAULT 'subscribe',
  status VARCHAR(16) DEFAULT 'sent',
  detail VARCHAR(512) DEFAULT '',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS pi_nodes(
  fridge_id VARCHAR(64) PRIMARY KEY,
  is_locked TINYINT, mock TINYINT, version VARCHAR(32),
  payload TEXT, last_seen DATETIME
);
CREATE TABLE IF NOT EXISTS events(
  id INT PRIMARY KEY AUTO_INCREMENT,
  type VARCHAR(32), actor VARCHAR(64), detail TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings(
  `key` VARCHAR(64) PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS buildings(
  name VARCHAR(64) PRIMARY KEY,
  fridge_id VARCHAR(64) NOT NULL
);
CREATE TABLE IF NOT EXISTS photos(
  name VARCHAR(128) PRIMARY KEY,
  data LONGBLOB NOT NULL,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS calls(
  id INT PRIMARY KEY AUTO_INCREMENT,
  fridge_id VARCHAR(64) NOT NULL,
  kind VARCHAR(16) NOT NULL,
  status VARCHAR(16) DEFAULT 'open',
  note VARCHAR(255) DEFAULT '',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  handled_at DATETIME,
  handled_by VARCHAR(64) DEFAULT ''
);
CREATE TABLE IF NOT EXISTS queue(
  id INT PRIMARY KEY AUTO_INCREMENT,
  fridge_id VARCHAR(64) NOT NULL,
  user_id INT NOT NULL,
  item_name VARCHAR(128) NOT NULL,
  category VARCHAR(64) DEFAULT '',
  quantity INT DEFAULT 1,
  status VARCHAR(16) DEFAULT 'waiting',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  notified_at DATETIME,
  fulfilled_item_id INT
);
"""

TABLES = ("users", "buildings", "items", "unlock_commands", "reminders", "pi_nodes",
          "events", "settings", "calls", "queue", "email_codes")

_local = threading.local()


def _mysql_connect():
    import pymysql

    host, _, port = os.environ["MYSQL_ADDRESS"].partition(":")
    kw = dict(host=host, port=int(port or 3306),
              user=os.environ.get("MYSQL_USERNAME") or "root",
              password=os.environ.get("MYSQL_PASSWORD") or "",
              charset="utf8mb4", autocommit=True,
              connect_timeout=8, read_timeout=15, write_timeout=15)
    try:
        return pymysql.connect(database=MYSQL_DB, **kw)
    except Exception:
        c = pymysql.connect(**kw)
        c.cursor().execute(f"CREATE DATABASE IF NOT EXISTS `{MYSQL_DB}` CHARACTER SET utf8mb4")
        c.select_db(MYSQL_DB)
        return c


def _norm_val(v):
    # DATETIME 列 pymysql 返回 datetime 对象，统一转字符串与 SQLite 的 JSON 形态一致
    import datetime as _dt
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time, _dt.timedelta)):
        return str(v)
    return v


class _MyRow:
    """兼容 sqlite3.Row：既支持 row["col"] 也支持 row[0]，dict(row) 可用。"""

    def __init__(self, keys, vals):
        vals = [_norm_val(v) for v in vals]
        self._keys = keys
        self._vals = vals
        self._map = dict(zip(keys, vals))

    def __getitem__(self, k):
        return self._vals[k] if isinstance(k, int) else self._map[k]

    def keys(self):
        return self._keys

    def get(self, k, default=None):
        return self._map.get(k, default)

    def __contains__(self, k):
        return k in self._map

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)


class _MyResult:
    def __init__(self, cur):
        self._cur = cur
        self._keys = [d[0] for d in cur.description] if cur.description else []
        self.lastrowid = cur.lastrowid

    def fetchone(self):
        r = self._cur.fetchone()
        return _MyRow(self._keys, r) if r is not None else None

    def fetchall(self):
        return [_MyRow(self._keys, r) for r in self._cur.fetchall()]


def _to_mysql(sql: str) -> str:
    sql = sql.replace("datetime('now','localtime')", "NOW()")
    # key 是 MySQL 保留字，settings 表的语句需反引号
    sql = sql.replace("settings(key, value)", "settings(`key`, value)")
    sql = sql.replace("WHERE key=?", "WHERE `key`=?")
    m = re.search(r"ON CONFLICT\([^)]*\)\s*DO UPDATE\s+SET\s+(.*)", sql, re.S | re.I)
    if m:
        sets = re.sub(r"excluded\.(\w+)", r"VALUES(\1)", m.group(1))
        sql = sql[:m.start()] + "ON DUPLICATE KEY UPDATE " + sets
    return sql.replace("?", "%s")


class _MyConn:
    """每线程一条 MySQL 连接（uvicorn 线程池复用，避免逐请求建连泄漏）。"""

    def __init__(self):
        c = getattr(_local, "conn", None)
        if c is None:
            c = _mysql_connect()
            _local.conn = c
        c.ping(reconnect=True)
        self._c = c

    def execute(self, sql, args=()):
        cur = self._c.cursor()
        if args:
            cur.execute(_to_mysql(sql), tuple(args))
        else:
            cur.execute(_to_mysql(sql))
        return _MyResult(cur)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def conn():
    if USING_MYSQL:
        return _MyConn()
    DB_PATH.parent.mkdir(exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)  # 自动提交
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=8000")
    return c


def _sqlite_single_col_unique(c, table: str, column: str) -> bool:
    for idx in c.execute(f"PRAGMA index_list({table})").fetchall():
        if not idx[2]:
            continue
        name = str(idx[1]).replace('"', '""')
        cols = [r[2] for r in c.execute(f'PRAGMA index_info("{name}")').fetchall()]
        if cols == [column]:
            return True
    return False


def _sqlite_fix_users_constraints(c):
    """邮箱允许重复、学生显示名允许重名：去掉 users 单列唯一索引（老库重建表）。"""
    if not (_sqlite_single_col_unique(c, "users", "email") or
            _sqlite_single_col_unique(c, "users", "web_username")):
        return

    c.execute("PRAGMA foreign_keys=OFF")
    c.execute("BEGIN IMMEDIATE")
    try:
        c.execute("""CREATE TABLE users_new(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          openid TEXT UNIQUE NOT NULL,
          name TEXT DEFAULT '',
          room TEXT DEFAULT '',
          phone TEXT DEFAULT '',
          role TEXT NOT NULL DEFAULT 'student',
          web_username TEXT,
          password_hash TEXT DEFAULT '',
          must_change_password INTEGER DEFAULT 0,
          email TEXT,
          student_id TEXT UNIQUE,
          email_verified INTEGER DEFAULT 0,
          created_at TEXT DEFAULT (datetime('now','localtime')),
          quota INTEGER NOT NULL DEFAULT 5,
          building TEXT DEFAULT '',
          quota_per_class INTEGER NOT NULL DEFAULT 8
        )""")
        old_cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
        new_cols = [r[1] for r in c.execute("PRAGMA table_info(users_new)").fetchall()]
        cols = [col for col in new_cols if col in old_cols]
        quoted = ",".join(f'"{col}"' for col in cols)
        c.execute(f"INSERT INTO users_new({quoted}) SELECT {quoted} FROM users")
        c.execute("DROP TABLE users")
        c.execute("ALTER TABLE users_new RENAME TO users")
        c.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise
    finally:
        c.execute("PRAGMA foreign_keys=ON")


def _mysql_remove_email_unique(c):
    rows = c.execute(
        "SELECT index_name AS index_name, non_unique AS non_unique, "
        "seq_in_index AS seq_in_index FROM information_schema.statistics "
        "WHERE table_schema=DATABASE() AND table_name='users' AND column_name='email'"
    ).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(row["index_name"], []).append(row)
    has_plain_index = False
    for name, items in grouped.items():
        single = len(items) == 1 and items[0]["seq_in_index"] == 1
        if not single:
            continue
        if items[0]["non_unique"]:
            has_plain_index = True
            continue
        quoted = str(name).replace("`", "``")
        c.execute(f"ALTER TABLE users DROP INDEX `{quoted}`")
    if not has_plain_index:
        c.execute("CREATE INDEX idx_users_email ON users(email)")


def _mysql_relax_web_username_unique(c):
    rows = c.execute(
        "SELECT index_name AS index_name, non_unique AS non_unique, "
        "seq_in_index AS seq_in_index FROM information_schema.statistics "
        "WHERE table_schema=DATABASE() AND table_name='users' AND column_name='web_username'"
    ).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(row["index_name"], []).append(row)
    for name, items in grouped.items():
        single = len(items) == 1 and items[0]["seq_in_index"] == 1
        if single and not items[0]["non_unique"]:
            quoted = str(name).replace("`", "``")
            c.execute(f"ALTER TABLE users DROP INDEX `{quoted}`")


def _migrate_web_username_to_name(c):
    """老学生账号的网站账号原本是学号，改为真实姓名用于管理页展示（登录仍用学号）。"""
    c.execute("UPDATE users SET web_username=name WHERE role='student' "
              "AND name<>'' AND web_username<>'' AND student_id<>'' "
              "AND web_username=student_id")


def init():
    if USING_MYSQL:
        c = conn()
        for stmt in SCHEMA_MYSQL.split(";"):
            if stmt.strip():
                c.execute(stmt)
        try:
            c.execute("ALTER TABLE users ADD COLUMN building VARCHAR(64) DEFAULT ''")
        except Exception:
            pass
        try:
            c.execute("ALTER TABLE items ADD COLUMN escalated INT DEFAULT 0")
        except Exception:
            pass
        try:
            c.execute("ALTER TABLE unlock_commands ADD COLUMN actor VARCHAR(64) DEFAULT ''")
        except Exception:
            pass
        for col, ddl in (("web_username", "VARCHAR(64)"),
                         ("password_hash", "VARCHAR(255) DEFAULT ''"),
                         ("must_change_password", "TINYINT DEFAULT 0"),
                         ("email", "VARCHAR(128)"),
                         ("student_id", "VARCHAR(32) UNIQUE"),
                         ("email_verified", "TINYINT DEFAULT 0"),
                         ("quota", "INT NOT NULL DEFAULT 5"),
                         ("quota_per_class", "INT NOT NULL DEFAULT 8")):
            try:
                c.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            except Exception:
                pass
        for col, ddl in (("stored_at", "VARCHAR(16)"), ("batch_no", "INT"),
                         ("group_id", "VARCHAR(32) DEFAULT ''"),
                         ("stored_quantity", "INT DEFAULT 0"),
                         ("last_take_token", "VARCHAR(64) DEFAULT ''")):
            try:
                c.execute(f"ALTER TABLE items ADD COLUMN {col} {ddl}")
            except Exception:
                pass
        for col, ddl in (("ip", "VARCHAR(45) DEFAULT ''"), ("hostname", "VARCHAR(64) DEFAULT ''"),
                         ("uptime_s", "INT DEFAULT 0"), ("nics", "TEXT"),
                         ("boot_id", "VARCHAR(32) DEFAULT ''"), ("power", "TEXT")):
            try:
                c.execute(f"ALTER TABLE pi_nodes ADD COLUMN {col} {ddl}")
            except Exception:
                pass
        c.execute("UPDATE items SET stored_quantity=quantity "
                  "WHERE stored_quantity IS NULL OR stored_quantity=0")
        _mysql_remove_email_unique(c)
        _mysql_relax_web_username_unique(c)
    else:
        with conn() as c:
            c.executescript(SCHEMA)
            try:
                c.execute("ALTER TABLE items ADD COLUMN volume_ml INTEGER")  # 人工修正体积，NULL=按类别先验
            except sqlite3.OperationalError:
                pass
            try:
                c.execute("ALTER TABLE users ADD COLUMN quota INTEGER NOT NULL DEFAULT 5")  # 在库类数上限
            except sqlite3.OperationalError:
                pass
            try:
                c.execute("ALTER TABLE users ADD COLUMN quota_per_class INTEGER NOT NULL DEFAULT 8")  # 每类件数上限
            except sqlite3.OperationalError:
                pass
            try:
                c.execute("ALTER TABLE users ADD COLUMN building TEXT DEFAULT ''")  # 所属楼宇，空=待补登记
            except sqlite3.OperationalError:
                pass
            try:
                c.execute("ALTER TABLE items ADD COLUMN escalated INTEGER DEFAULT 0")  # 超期未处理标记
            except sqlite3.OperationalError:
                pass
            try:
                c.execute("ALTER TABLE unlock_commands ADD COLUMN actor TEXT DEFAULT ''")  # 发起人(openid或kiosk)
            except sqlite3.OperationalError:
                pass
            for sql in ("ALTER TABLE users ADD COLUMN web_username TEXT",
                        "ALTER TABLE users ADD COLUMN password_hash TEXT DEFAULT ''",
                        "ALTER TABLE users ADD COLUMN must_change_password INTEGER DEFAULT 0",
                        "ALTER TABLE users ADD COLUMN email TEXT",
                        "ALTER TABLE users ADD COLUMN student_id TEXT",
                        "ALTER TABLE users ADD COLUMN email_verified INTEGER DEFAULT 0",
                        "ALTER TABLE items ADD COLUMN stored_at TEXT",
                        "ALTER TABLE items ADD COLUMN batch_no INTEGER",
                        "ALTER TABLE items ADD COLUMN group_id TEXT DEFAULT ''",
                        "ALTER TABLE items ADD COLUMN stored_quantity INTEGER DEFAULT 0",
                        "ALTER TABLE items ADD COLUMN last_take_token TEXT DEFAULT ''"):
                try:
                    c.execute(sql)
                except sqlite3.OperationalError:
                    pass
            c.execute("UPDATE items SET stored_quantity=quantity "
                      "WHERE stored_quantity IS NULL OR stored_quantity=0")
            for sql in ("ALTER TABLE pi_nodes ADD COLUMN ip TEXT DEFAULT ''",
                        "ALTER TABLE pi_nodes ADD COLUMN hostname TEXT DEFAULT ''",
                        "ALTER TABLE pi_nodes ADD COLUMN uptime_s INTEGER DEFAULT 0",
                        "ALTER TABLE pi_nodes ADD COLUMN nics TEXT",
                        "ALTER TABLE pi_nodes ADD COLUMN boot_id TEXT DEFAULT ''",
                        "ALTER TABLE pi_nodes ADD COLUMN power TEXT"):
                try:
                    c.execute(sql)
                except sqlite3.OperationalError:
                    pass
            _sqlite_fix_users_constraints(c)
    _migrate_web_username_to_name(conn())
    # 老数据回填：存放日期取登记日期，批次编号按同一公式重算（幂等）
    import batch
    c = conn()
    rs = c.execute("SELECT id, created_at, stored_at, batch_no FROM items "
                   "WHERE stored_at IS NULL OR stored_at='' OR batch_no IS NULL").fetchall()
    for r in rs:
        d = str(r["created_at"])[:10]
        if len(d) != 10:
            continue
        c.execute("UPDATE items SET stored_at=?, batch_no=? WHERE id=?",
                  (d, batch.batch_no(d), r["id"]))
    if not conn().execute("SELECT name FROM buildings LIMIT 1").fetchone():
        conn().execute("INSERT INTO buildings(name, fridge_id) VALUES(?, ?)", ("主楼", "fridge-01"))


def get_setting(key: str, default: str = "") -> str:
    row = conn().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    with conn() as c:
        c.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def log_event(type_: str, actor: str, detail: str = ""):
    with conn() as c:
        c.execute("INSERT INTO events(type, actor, detail) VALUES(?,?,?)",
                  (type_, actor, detail))


# ---------- 照片（盘点/清理留痕）：容器文件系统不可靠，统一落库 ----------
def save_photo(name: str, blob: bytes):
    with conn() as c:
        c.execute("INSERT INTO photos(name, data) VALUES(?, ?) "
                  "ON CONFLICT(name) DO UPDATE SET data=excluded.data", (name, blob))


def load_photo(name: str):
    row = conn().execute("SELECT data FROM photos WHERE name=?", (name,)).fetchone()
    return bytes(row["data"]) if row else None


def delete_old_photos(days: int):
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    conn().execute("DELETE FROM photos WHERE created_at < ?", (cutoff,))
