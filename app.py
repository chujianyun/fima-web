#!/usr/bin/env python3
"""Fima 财务报销系统：零依赖本地 Web 服务。"""
from __future__ import annotations

import json
import mimetypes
import os
import hashlib
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("FIMA_DB", ROOT / "data" / "fima.db"))
UPLOAD_DIR = ROOT / "uploads"

SCHEMA = """
CREATE TABLE IF NOT EXISTS expenses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  expense_no TEXT UNIQUE NOT NULL,
  title TEXT NOT NULL,
  category TEXT NOT NULL,
  amount REAL NOT NULL CHECK(amount > 0),
  expense_date TEXT NOT NULL,
  description TEXT DEFAULT '',
  applicant TEXT NOT NULL,
  department TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',
  invoice_name TEXT,
  invoice_path TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  expense_id INTEGER NOT NULL,
  action TEXT NOT NULL,
  operator TEXT NOT NULL,
  comment TEXT DEFAULT '',
  from_status TEXT,
  to_status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(expense_id) REFERENCES expenses(id)
);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  display_name TEXT,
  password_hash TEXT NOT NULL,
  password_salt TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);
"""

SESSION_COOKIE = "fima_session"
SESSION_MAX_AGE = 60 * 60 * 24
CLI_LOGIN_MAX_AGE = 5 * 60
cli_logins = {}
cli_logins_lock = threading.Lock()

STATUS_LABELS = {
    "draft": "草稿", "submitted": "待主管审核", "manager_approved": "待财务审核",
    "finance_approved": "待打款", "paid": "已打款", "rejected": "已驳回",
}
TRANSITIONS = {
    "submit": ({"draft", "rejected"}, "submitted", "提交报销"),
    "manager-approve": ({"submitted"}, "manager_approved", "主管通过"),
    "finance-approve": ({"manager_approved"}, "finance_approved", "财务通过"),
    "reject": ({"submitted", "manager_approved"}, "rejected", "驳回"),
    "pay": ({"finance_approved"}, "paid", "确认打款"),
}

def now():
    return datetime.now().isoformat(timespec="seconds")

def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(SCHEMA)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "display_name" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN display_name TEXT")
        # 仅在首次初始化时创建演示账号，不会覆盖已有用户的密码。
        if not conn.execute("SELECT 1 FROM users WHERE username=?", ("wuming",)).fetchone():
            salt = secrets.token_hex(16)
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash,password_salt,created_at) VALUES(?,?,?,?,?)",
                ("wuming", "悟鸣", password_hash("ai", salt), salt, now()),
            )
        else:
            conn.execute("UPDATE users SET display_name=? WHERE username=? AND (display_name IS NULL OR display_name='')", ("悟鸣", "wuming"))

def password_hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("ascii"), n=2**14, r=8, p=1).hex()

def expense_dict(conn, row):
    item = dict(row)
    item["status_label"] = STATUS_LABELS.get(item["status"], item["status"])
    logs = conn.execute("SELECT * FROM workflow_logs WHERE expense_id=? ORDER BY id DESC", (item["id"],)).fetchall()
    item["logs"] = [dict(x) for x in logs]
    return item

class Handler(BaseHTTPRequestHandler):
    server_version = "Fima/1.2.0"

    def log_message(self, fmt, *args):
        print(f"[{now()}] {self.address_string()} {fmt % args}")

    def send_json(self, data, status=200, headers=None):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers(); self.wfile.write(raw)

    def read_json(self):
        size = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(size) or b"{}")

    def read_upload(self):
        """解析单文件 multipart/form-data（兼容 Python 3.13+）。"""
        content_type = self.headers.get("Content-Type", "")
        if "boundary=" not in content_type:
            raise ValueError("上传格式无效")
        boundary = content_type.split("boundary=", 1)[1].strip().strip('"').encode()
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        for part in raw.split(b"--" + boundary):
            if b"Content-Disposition:" not in part or b'name="file"' not in part:
                continue
            header, sep, content = part.lstrip(b"\r\n").partition(b"\r\n\r\n")
            if not sep:
                continue
            disposition = next((x for x in header.decode("utf-8", "replace").split("\r\n") if x.lower().startswith("content-disposition:")), "")
            marker = 'filename="'
            if marker not in disposition:
                raise ValueError("请选择发票文件")
            filename = disposition.split(marker, 1)[1].split('"', 1)[0]
            return Path(filename).name, content.rstrip(b"\r\n")
        raise ValueError("请选择发票文件")

    def serve_file(self, path):
        if not path.exists() or not path.is_file():
            return self.send_error(404)
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)

    def current_user(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get(SESSION_COOKIE)
        if not morsel:
            return None
        with db() as conn:
            return conn.execute(
                "SELECT users.id,users.username,users.display_name FROM sessions JOIN users ON users.id=sessions.user_id "
                "WHERE sessions.token=? AND sessions.expires_at>?",
                (morsel.value, now()),
            ).fetchone()

    def require_auth(self):
        user = self.current_user()
        if not user:
            self.send_json({"error": "请先登录", "code": "unauthorized"}, 401)
            return None
        return user

    def session_cookie(self, token, max_age=SESSION_MAX_AGE):
        return f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"

    def clear_expired_cli_logins(self):
        expired = [login_id for login_id, login in cli_logins.items() if login["expires_at"] <= time.time()]
        for login_id in expired:
            del cli_logins[login_id]

    def do_GET(self):
        p = urlparse(self.path)
        if p.path == "/": return self.serve_file(ROOT / "static" / "index.html")
        if p.path == "/api/health": return self.send_json({"ok": True, "version": "1.2.0"})
        if p.path.startswith("/api/cli-login/"):
            login_id = p.path.removeprefix("/api/cli-login/").strip("/")
            poll_token = parse_qs(p.query).get("token", [""])[0]
            with cli_logins_lock:
                self.clear_expired_cli_logins()
                login = cli_logins.get(login_id)
                if not login or not secrets.compare_digest(poll_token, login["poll_token"]):
                    return self.send_json({"error": "CLI 登录请求无效或已过期"}, 404)
                if "cookie" not in login:
                    return self.send_json({"status": "pending"})
                result = {"status": "complete", "cookie": login["cookie"], "username": login["username"]}
                del cli_logins[login_id]
                return self.send_json(result)
        if p.path == "/api/me":
            user = self.require_auth()
            return self.send_json({"username": user["username"], "display_name": user["display_name"] or user["username"]}) if user else None
        if p.path.startswith("/api/") and not self.require_auth(): return
        if p.path == "/api/expenses":
            status = parse_qs(p.query).get("status", [""])[0]
            with db() as conn:
                rows = conn.execute("SELECT * FROM expenses" + (" WHERE status=?" if status else "") + " ORDER BY id DESC", ((status,) if status else ())).fetchall()
                return self.send_json([expense_dict(conn, x) for x in rows])
        if p.path.startswith("/api/expenses/"):
            try: eid = int(p.path.split("/")[3])
            except (ValueError, IndexError): return self.send_json({"error":"无效 ID"}, 400)
            with db() as conn:
                row = conn.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
                return self.send_json(expense_dict(conn, row) if row else {"error":"报销单不存在"}, 200 if row else 404)
        if p.path.startswith("/uploads/"):
            if not self.require_auth(): return
            safe = Path(p.path).name
            return self.serve_file(UPLOAD_DIR / safe)
        self.send_error(404)

    def do_POST(self):
        p = urlparse(self.path).path
        if p == "/api/cli-login":
            with cli_logins_lock:
                self.clear_expired_cli_logins()
                login_id = secrets.token_urlsafe(16)
                cli_logins[login_id] = {
                    "browser_token": secrets.token_urlsafe(32),
                    "poll_token": secrets.token_urlsafe(32),
                    "expires_at": time.time() + CLI_LOGIN_MAX_AGE,
                }
                login = cli_logins[login_id]
            return self.send_json({"id": login_id, "browser_token": login["browser_token"], "poll_token": login["poll_token"]})
        if p.startswith("/api/cli-login/") and p.endswith("/complete"):
            login_id = p.removeprefix("/api/cli-login/").removesuffix("/complete").strip("/")
            try: browser_token = self.read_json().get("browser_token", "")
            except (ValueError, KeyError): browser_token = ""
            user = self.current_user()
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
            with cli_logins_lock:
                self.clear_expired_cli_logins()
                login = cli_logins.get(login_id)
                if not login or not secrets.compare_digest(browser_token, login["browser_token"]):
                    return self.send_json({"error": "浏览器登录请求无效或已过期"}, 404)
                if not user or not cookie:
                    return self.send_json({"error": "请先在网页完成登录"}, 401)
                login["cookie"] = f"{SESSION_COOKIE}={cookie.value}"
                login["username"] = user["username"]
            return self.send_json({"ok": True})
        if p == "/api/login":
            try:
                data = self.read_json()
                username, password = data.get("username", ""), data.get("password", "")
                with db() as conn:
                    user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
                    if not user or not secrets.compare_digest(password_hash(password, user["password_salt"]), user["password_hash"]):
                        return self.send_json({"error": "用户名或密码错误"}, 401)
                    token = secrets.token_urlsafe(32)
                    conn.execute("DELETE FROM sessions WHERE expires_at<=?", (now(),))
                    expires_at = (datetime.now() + timedelta(seconds=SESSION_MAX_AGE)).isoformat(timespec="seconds")
                    conn.execute("INSERT INTO sessions(token,user_id,expires_at,created_at) VALUES(?,?,?,?)", (token, user["id"], expires_at, now()))
                return self.send_json({"username": username, "display_name": user["display_name"] or username}, headers={"Set-Cookie": self.session_cookie(token)})
            except (ValueError, KeyError, sqlite3.Error) as e:
                return self.send_json({"error": str(e) or "登录请求无效"}, 400)
        if p == "/api/logout":
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            morsel = cookie.get(SESSION_COOKIE)
            if morsel:
                with db() as conn:
                    conn.execute("DELETE FROM sessions WHERE token=?", (morsel.value,))
            return self.send_json({"ok": True}, headers={"Set-Cookie": self.session_cookie("", 0)})
        if p.startswith("/api/") and not self.require_auth(): return
        if p == "/api/expenses":
            try:
                data = self.read_json(); required = ("title", "category", "amount", "expense_date")
                if any(not data.get(x) for x in required): raise ValueError("请填写标题、类别、金额和发生日期")
                amount = float(data["amount"])
                if amount <= 0: raise ValueError("金额必须大于 0")
                stamp = datetime.now().strftime("%Y%m%d")
                no = f"BX-{stamp}-{uuid.uuid4().hex[:6].upper()}"
                t = now()
                with db() as conn:
                    cur = conn.execute("INSERT INTO expenses(expense_no,title,category,amount,expense_date,description,applicant,department,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (no,data["title"],data["category"],amount,data["expense_date"],data.get("description",""),data.get("applicant","王小明"),data.get("department","产品研发部"),"draft",t,t))
                    conn.execute("INSERT INTO workflow_logs(expense_id,action,operator,comment,from_status,to_status,created_at) VALUES(?,?,?,?,?,?,?)",(cur.lastrowid,"create",data.get("applicant","王小明"),"创建报销单",None,"draft",t))
                    row = conn.execute("SELECT * FROM expenses WHERE id=?",(cur.lastrowid,)).fetchone()
                    return self.send_json(expense_dict(conn,row),201)
            except (ValueError, KeyError, sqlite3.Error) as e: return self.send_json({"error":str(e)},400)
        if p.endswith("/invoice") and p.startswith("/api/expenses/"):
            try: eid=int(p.split("/")[3])
            except (ValueError,IndexError): return self.send_json({"error":"无效 ID"},400)
            try:
                filename, content = self.read_upload()
                suffix=Path(filename).suffix.lower()
                if suffix not in {".pdf",".png",".jpg",".jpeg"}: raise ValueError("仅支持 PDF、PNG、JPG")
                name=f"{eid}-{uuid.uuid4().hex[:8]}{suffix}"; (UPLOAD_DIR/name).write_bytes(content)
                with db() as conn:
                    if not conn.execute("SELECT 1 FROM expenses WHERE id=?",(eid,)).fetchone(): raise ValueError("报销单不存在")
                    conn.execute("UPDATE expenses SET invoice_name=?,invoice_path=?,updated_at=? WHERE id=?",(filename,f"/uploads/{name}",now(),eid))
                return self.send_json({"ok":True,"invoice_name":filename,"invoice_path":f"/uploads/{name}"})
            except (ValueError,KeyError) as e: return self.send_json({"error":str(e)},400)
        if p.startswith("/api/expenses/"):
            parts=p.strip("/").split("/")
            if len(parts)==4 and parts[3] in TRANSITIONS:
                try: eid=int(parts[2]); data=self.read_json(); action=parts[3]
                except (ValueError,IndexError,json.JSONDecodeError): return self.send_json({"error":"请求无效"},400)
                allowed,target,label=TRANSITIONS[action]
                with db() as conn:
                    row=conn.execute("SELECT * FROM expenses WHERE id=?",(eid,)).fetchone()
                    if not row: return self.send_json({"error":"报销单不存在"},404)
                    if row["status"] not in allowed: return self.send_json({"error":f"当前状态“{STATUS_LABELS[row['status']]}”不能执行此操作"},409)
                    if action=="submit" and not row["invoice_path"]: return self.send_json({"error":"提交前请先上传发票"},409)
                    operator=data.get("operator", {"manager-approve":"李主管","finance-approve":"陈会计","pay":"陈出纳"}.get(action,"王小明"))
                    t=now(); conn.execute("UPDATE expenses SET status=?,updated_at=? WHERE id=?",(target,t,eid))
                    conn.execute("INSERT INTO workflow_logs(expense_id,action,operator,comment,from_status,to_status,created_at) VALUES(?,?,?,?,?,?,?)",(eid,action,operator,data.get("comment",label),row["status"],target,t))
                    updated=conn.execute("SELECT * FROM expenses WHERE id=?",(eid,)).fetchone()
                    return self.send_json(expense_dict(conn,updated))
        self.send_error(404)

if __name__ == "__main__":
    import argparse
    parser=argparse.ArgumentParser(description="Fima 财务报销 Web 服务")
    parser.add_argument("--host",default="127.0.0.1"); parser.add_argument("--port",type=int,default=8000)
    args=parser.parse_args(); init_db()
    print(f"Fima Web 已启动：http://{args.host}:{args.port}")
    ThreadingHTTPServer((args.host,args.port),Handler).serve_forever()
