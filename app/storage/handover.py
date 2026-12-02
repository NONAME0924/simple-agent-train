"""專案與論文交接：把程式快照下來，在背景由 AI 分層分析（逐檔 → 模組 → 架構），產生「怎麼打開」、
程式地圖、（論文）實驗與程式對照，最後依統整文件出簡答題並評分。

設計重點
- 邊做邊存：每個檔案分析完就寫進資料庫，中斷或重啟後從沒做完的地方繼續；重新分析時沒改過的檔案沿用舊摘要。
- 分析結果都能改，修改前的版本存在 handover_doc_history（只增不改）。
- 先用 AST 解析出「專案事實清單」（每個檔案定義的函式、匯入、檔案之間的使用關係、外部套件、入口、環境變數），
  notebook 只讀程式格與說明格；後面每一步 AI 都帶著事實清單，寫完再檢查提到的檔案是否真的存在。
- 題目是指導教授角度的四選一，檢查概念而不是記憶；正確答案的出處原文必須能在統整文件中逐字找到，找不到就丟掉。
"""
import ast
import datetime
import hashlib
import random
import sys
import io
import json
import re
import shutil
import sqlite3
import threading
import zipfile
from pathlib import Path, PurePosixPath

import httpx

from app.config import CONTEXT_TOKENS, DEFAULT_MODEL, HANDOVER_DIR, MODEL_READ_TIMEOUT, OLLAMA_BASE_URL
from app.logging_setup import log

MAX_FILES = 60                 # 一般專案約 50 個檔案，留一點餘裕
MAX_FILE_BYTES = 2 * 1024 * 1024  # 一般檔案超過就略過（多半是資料或產生的程式）；notebook 不限大小，只讀程式格與說明格
MAX_ZIP_BYTES = 500 * 1024 * 1024
CHUNK_CHARS = 12000            # 長檔案切塊，每塊分別摘要後再合併
QUESTION_COUNT = 10
CODE_SUFFIXES = {".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".java", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".go",
                 ".rs", ".rb", ".php", ".m", ".r", ".jl", ".scala", ".kt", ".swift", ".lua", ".sh", ".bat", ".ps1", ".sql",
                 ".html", ".css", ".vue", ".ipynb", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".json", ".md", ".txt", ".rst"}
SKIP_DIRS = {".git", ".venv", "venv", "env", "__pycache__", "node_modules", ".pytest_cache", ".idea", ".vscode", "dist", "build",
             "runtime", ".mypy_cache", ".ipynb_checkpoints", "site-packages"}
SKIP_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "requirements.lock.txt"}
OPEN_HINTS = ("readme", "requirements", "setup.py", "setup.cfg", "pyproject.toml", "environment.yml", "environment.yaml",
              "package.json", "makefile", "dockerfile", "run.sh", "start", "launch", "main.", "train.", "app.", "manage.py", ".env.example")
STEPS = [("map", "程式地圖與事實清單"), ("open", "找出怎麼打開"), ("files", "逐檔分析"), ("modules", "模組整理"),
         ("arch", "架構與運作邏輯"), ("experiments", "實驗與程式對照"), ("questions", "出題")]
DOC_KEYS = {"open": "怎麼打開", "arch": "架構與運作邏輯", "modules": "模組說明"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS handovers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                 -- project | paper
    name TEXT NOT NULL,
    owner_id TEXT NOT NULL, owner_name TEXT NOT NULL,
    project_id TEXT,                    -- 程式碼來自哪個共享專案；成員可以看
    source TEXT NOT NULL,               -- project | zip
    pdf_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | running | done | failed | stopped
    step TEXT NOT NULL DEFAULT '',
    progress TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    file_count INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS handover_files (
    handover_id INTEGER NOT NULL REFERENCES handovers(id) ON DELETE CASCADE,
    path TEXT NOT NULL, sha TEXT NOT NULL, lines INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY (handover_id, path)
);
CREATE TABLE IF NOT EXISTS handover_docs (
    handover_id INTEGER NOT NULL REFERENCES handovers(id) ON DELETE CASCADE,
    key TEXT NOT NULL, content TEXT NOT NULL,
    edited_by TEXT NOT NULL DEFAULT '', edited_by_name TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
    PRIMARY KEY (handover_id, key)
);
CREATE TABLE IF NOT EXISTS handover_doc_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handover_id INTEGER NOT NULL, key TEXT NOT NULL, content TEXT NOT NULL,
    editor_name TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handover_experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handover_id INTEGER NOT NULL REFERENCES handovers(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    label TEXT NOT NULL, content TEXT NOT NULL DEFAULT '', script TEXT NOT NULL DEFAULT '',
    config TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '', how TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ai',  -- ai | confirmed | missing
    updated_by_name TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handover_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handover_id INTEGER NOT NULL REFERENCES handovers(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    module TEXT NOT NULL DEFAULT '', question TEXT NOT NULL, answer TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',    -- 標準答案在文件中的出處原文
    updated_by_name TEXT NOT NULL DEFAULT 'AI', updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handover_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handover_id INTEGER NOT NULL REFERENCES handovers(id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL,
    user_id TEXT NOT NULL, user_name TEXT NOT NULL,
    question TEXT NOT NULL, answer TEXT NOT NULL,
    correct INTEGER NOT NULL, feedback TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts ON handover_attempts(handover_id, id DESC);
CREATE TABLE IF NOT EXISTS handover_members (
    handover_id INTEGER NOT NULL REFERENCES handovers(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL, added_at TEXT NOT NULL,
    PRIMARY KEY (handover_id, user_id)
);
"""


class HandoverError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Stopped(Exception):
    pass


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _name(user):
    return user.get("real_name") or user["username"]


def _norm(text):
    return re.sub(r"[\s`*_#>\-|，。、：:；;（）()「」\"'.,!?！？]", "", text or "").lower()


# ---------------------------------------------------------------- 模型
def chat(system, user, json_mode=False, max_tokens=2048):
    """呼叫 Ollama（非串流）。測試時可替換這個函式。"""
    if not DEFAULT_MODEL:
        raise RuntimeError("尚未設定 DEFAULT_MODEL，無法分析。")
    payload = {"model": DEFAULT_MODEL, "stream": False,
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
               "options": {"num_ctx": CONTEXT_TOKENS, "num_predict": max_tokens, "temperature": 0.2}}
    if json_mode:
        payload["format"] = "json"
    # Qwen3 等推理模型預設會先輸出很長的思考，會用掉 num_predict 讓正文變短或空白；分析時關閉思考。
    # 不支援 think 參數的模型會回錯誤，那就拿掉參數再送一次。
    payload["think"] = False
    response = httpx.post(f"{OLLAMA_BASE_URL}/api/chat", json=payload, timeout=httpx.Timeout(MODEL_READ_TIMEOUT, connect=10))
    if response.status_code != 200 and "think" in response.text:
        payload.pop("think")
        response = httpx.post(f"{OLLAMA_BASE_URL}/api/chat", json=payload, timeout=httpx.Timeout(MODEL_READ_TIMEOUT, connect=10))
    if response.status_code != 200:
        raise RuntimeError(f"Ollama HTTP {response.status_code}: {response.text[:300]}")
    data = response.json()
    if data.get("error"):
        raise RuntimeError(data["error"])
    text = (data.get("message") or {}).get("content", "")
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # 少數模型把思考寫在正文裡


def chat_json(system, user, max_tokens=2048):
    """要求模型回 JSON；解析失敗再試一次。"""
    last = ""
    for attempt in range(2):
        text = chat(system, user + ("" if attempt == 0 else "\n\n上一次的輸出不是合法 JSON，請只輸出 JSON。"), json_mode=True, max_tokens=max_tokens)
        last = text
        match = re.search(r"[\[{].*[\]}]", text, re.S)
        try:
            return json.loads(match.group(0) if match else text)
        except (json.JSONDecodeError, AttributeError):
            continue
    raise RuntimeError(f"模型沒有回傳合法 JSON：{last[:200]}")


SYSTEM = ("你是協助實驗室交接的程式分析助理，用繁體中文（台灣用語）寫作，對象是要接手專案的學弟妹。\n"
          "規則：1. 只根據提供的程式內容與「專案事實清單」寫，程式裡有寫的就直接說明它做了什麼，不要說不確定。"
          "2. 不要假設一般專案會有的東西（requirements.txt、資料庫、API、設定檔等），事實清單沒有的就不要提。"
          "3. 只能提事實清單裡存在的檔案、函式與套件名稱。4. 不要使用 ❓、⚠️ 等符號。"
          "5. 提到程式位置用 `路徑:行數` 的格式（notebook 用 `檔名 cell 編號`）。")


# ---------------------------------------------------------------- 資料庫
class HandoverManager:
    def __init__(self, root=None):
        self.root = Path(root or HANDOVER_DIR)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "handover.db"
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            for action in ("UPDATE", "DELETE"):
                conn.execute(f"""CREATE TRIGGER IF NOT EXISTS doc_history_no_{action.lower()} BEFORE {action} ON handover_doc_history
                    BEGIN SELECT RAISE(ABORT, '修改紀錄只能新增'); END""")
            if "share_all" not in {r["name"] for r in conn.execute("PRAGMA table_info(handovers)")}:
                conn.execute("ALTER TABLE handovers ADD COLUMN share_all INTEGER NOT NULL DEFAULT 0")  # 1＝全實驗室都看得到
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(handover_questions)")}
            if "options" not in cols:  # 舊版是簡答題；改成四選一，answer 欄位改當「解析」
                conn.execute("ALTER TABLE handover_questions ADD COLUMN options TEXT NOT NULL DEFAULT '[]'")
                conn.execute("ALTER TABLE handover_questions ADD COLUMN correct INTEGER NOT NULL DEFAULT 0")
        self._stop = set()
        self._lock = threading.Lock()
        self._worker = None

    def _conn(self):
        conn = sqlite3.connect(self.db, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def code_dir(self, handover_id):
        return self.root / str(int(handover_id)) / "code"

    def pdf_path(self, handover_id):
        return self.root / str(int(handover_id)) / "paper.pdf"

    # ---------- 權限 ----------
    def get(self, handover_id):
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM handovers WHERE id=?", (handover_id,)).fetchone()
        return dict(row) if row else None

    def can_access(self, user, item):
        """看得到也能改的人：交接人、被分享的成員、設為全實驗室公開時的所有人、程式來源共享專案的成員；管理員看得到。"""
        if not item:
            return False
        if item["owner_id"] == user["id"] or user["role"] == "admin" or item.get("share_all"):
            return True
        with self._conn() as conn:
            if conn.execute("SELECT 1 FROM handover_members WHERE handover_id=? AND user_id=?", (item["id"], user["id"])).fetchone():
                return True
        if item["project_id"]:
            from app.storage.memory import memory_manager
            return memory_manager.project_role(item["project_id"], user["id"]) is not None
        return False

    # ---------- 分享 ----------
    def _require_owner(self, handover_id, user):
        item = self.require(handover_id, user)
        if item["owner_id"] != user["id"] and user["role"] != "admin":
            raise HandoverError("只有建立這份交接的人或管理員可以管理分享。", 403)
        return item

    def members(self, handover_id, user):
        item = self.require(handover_id, user)
        from app.storage.users import user_manager
        with self._conn() as conn:
            ids = [r["user_id"] for r in conn.execute("SELECT user_id FROM handover_members WHERE handover_id=? ORDER BY added_at", (handover_id,))]
        people = []
        for uid in ids:
            u = user_manager.get(uid)
            if u:
                people.append({"id": uid, "username": u["username"], "real_name": u.get("real_name") or ""})
        project = None
        if item["project_id"]:
            from app.storage.memory import memory_manager
            p = memory_manager.get_project(item["project_id"])
            project = p["name"] if p else None
        return {"owner_name": item["owner_name"], "share_all": bool(item.get("share_all")), "members": people, "project": project,
                "can_manage": item["owner_id"] == user["id"] or user["role"] == "admin"}

    def add_member(self, handover_id, username, user):
        item = self._require_owner(handover_id, user)
        from app.storage.users import user_manager
        target = user_manager.find((username or "").strip())
        if not target or target["status"] != "active":
            raise HandoverError("找不到這個帳號，或帳號尚未啟用。", 404)
        if target["id"] == item["owner_id"]:
            raise HandoverError("這是交接人自己。")
        with self._conn() as conn:
            conn.execute("INSERT OR IGNORE INTO handover_members (handover_id, user_id, added_at) VALUES (?,?,?)", (handover_id, target["id"], _now()))
        try:
            from app.storage.notifications import notify
            notify(target["id"], user, "有交接分享給你", f"{_name(user)} 把交接「{item['name']}」分享給你。", f"handover:{handover_id}")
        except Exception:
            log("handover.notify_failed", level=30, exc_info=True)
        log("handover.shared", handover_id=handover_id, user_id=target["id"], by=user["id"])
        return self.members(handover_id, user)

    def remove_member(self, handover_id, member_id, user):
        item = self.require(handover_id, user)
        if member_id != user["id"]:  # 自己可以退出，移除別人要交接人或管理員
            self._require_owner(handover_id, user)
        with self._conn() as conn:
            conn.execute("DELETE FROM handover_members WHERE handover_id=? AND user_id=?", (handover_id, member_id))
        return self.members(handover_id, user) if self.can_access(user, self.get(handover_id)) else {"left": True}

    def set_share_all(self, handover_id, value, user):
        self._require_owner(handover_id, user)
        self._set(handover_id, share_all=1 if value else 0)
        return self.members(handover_id, user)

    def require(self, handover_id, user):
        item = self.get(handover_id)
        if not self.can_access(user, item):
            raise HandoverError("找不到這份交接。", 404)
        return item

    def list_for(self, user):
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM handovers ORDER BY updated_at DESC")]
        return [self._public(r) for r in rows if self.can_access(user, r)]

    @staticmethod
    def _public(row):
        return {**row, "progress": json.loads(row["progress"] or "{}")}

    # ---------- 建立 ----------
    def _collect(self, src, dest):
        """把來源資料夾裡的程式與說明文件複製到快照；回傳檔案數。"""
        picked = []
        for path in sorted(Path(src).rglob("*")):
            rel = path.relative_to(src)
            if any(part in SKIP_DIRS or part.startswith(".") and part not in {".env.example"} for part in rel.parts[:-1]):
                continue
            if not path.is_file() or path.is_symlink() or path.name in SKIP_NAMES:
                continue
            if path.suffix.lower() not in CODE_SUFFIXES and path.name.lower() not in {"makefile", "dockerfile", ".env.example"}:
                continue
            if path.suffix.lower() != ".ipynb" and path.stat().st_size > MAX_FILE_BYTES:
                continue
            picked.append((rel, path))
        if not picked:
            raise HandoverError("找不到可以分析的程式或說明文件。")
        if len(picked) > MAX_FILES:
            raise HandoverError(f"共有 {len(picked)} 個程式與文件檔案，超過上限 {MAX_FILES} 個；請只放主要的程式碼後再試。")
        for rel, path in picked:
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        return len(picked)

    def _extract_zip(self, data, dest):
        if len(data) > MAX_ZIP_BYTES:
            raise HandoverError("壓縮檔超過 500 MB。")
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise HandoverError("不是有效的 .zip 檔。")
        tmp = dest.parent / "unzip"
        shutil.rmtree(tmp, ignore_errors=True)
        total = 0
        with archive:
            for info in archive.infolist():
                name = PurePosixPath(info.filename.replace("\\", "/"))
                if info.is_dir() or name.is_absolute() or ".." in name.parts:
                    continue
                total += info.file_size
                if total > 2 * 1024 * 1024 * 1024:
                    raise HandoverError("壓縮檔解開後太大（超過 2 GB）。")
                if info.file_size > MAX_FILE_BYTES and not info.filename.lower().endswith(".ipynb"):
                    continue
                target = tmp.joinpath(*name.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(info))
        # 只有一層資料夾時往下一層，路徑比較乾淨
        root = tmp
        children = [p for p in tmp.iterdir()] if tmp.exists() else []
        if len(children) == 1 and children[0].is_dir():
            root = children[0]
        try:
            return self._collect(root, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def create(self, user, kind, name, project_id=None, zip_data=None, pdf_data=None, pdf_name=""):
        if kind not in ("project", "paper"):
            raise HandoverError("類型須為專案或論文。")
        name = " ".join((name or "").split())[:80]
        if not name:
            raise HandoverError("請填寫名稱。")
        if bool(project_id) == bool(zip_data):
            raise HandoverError("請選擇共享專案，或上傳 .zip（擇一）。")
        if kind == "paper" and not pdf_data:
            raise HandoverError("論文類型請上傳論文 PDF。")
        if pdf_data and not pdf_data.startswith(b"%PDF-"):
            raise HandoverError("論文檔案不是 PDF。")
        if project_id:
            from app.storage.memory import memory_manager
            if not memory_manager.get_project(project_id) or memory_manager.project_role(project_id, user["id"]) is None:
                raise HandoverError("找不到這個專案，或你不是專案成員。", 404)
        now = _now()
        with self._conn() as conn:
            hid = conn.execute("""INSERT INTO handovers (kind, name, owner_id, owner_name, project_id, source, pdf_name, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)""", (kind, name, user["id"], _name(user), project_id, "project" if project_id else "zip",
                                                 (pdf_name or "paper.pdf")[:120] if pdf_data else "", now, now)).lastrowid
        try:
            dest = self.code_dir(hid)
            dest.mkdir(parents=True, exist_ok=True)
            if project_id:
                from app.storage.workspace import project_workspace
                count = self._collect(Path(project_workspace(project_id)), dest)
            else:
                count = self._extract_zip(zip_data, dest)
            if pdf_data:
                self.pdf_path(hid).write_bytes(pdf_data)
        except BaseException:
            with self._conn() as conn:
                conn.execute("DELETE FROM handovers WHERE id=?", (hid,))
            shutil.rmtree(self.root / str(hid), ignore_errors=True)
            raise
        with self._conn() as conn:
            conn.execute("UPDATE handovers SET file_count=? WHERE id=?", (count, hid))
        log("handover.created", handover_id=hid, kind=kind, files=count, user_id=user["id"])
        self.start()
        return self._public(self.get(hid))

    def reanalyze(self, handover_id, user):
        """重新抓一次程式（來源是共享專案時）並重跑；沒改過的檔案沿用舊摘要。"""
        item = self.require(handover_id, user)
        if item["status"] in ("queued", "running"):
            raise HandoverError("分析還在進行中。", 409)
        if item["source"] == "project":
            from app.storage.workspace import project_workspace
            dest = self.code_dir(handover_id)
            tmp = dest.parent / "code_new"
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            count = self._collect(Path(project_workspace(item["project_id"])), tmp)
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
            with self._conn() as conn:
                conn.execute("UPDATE handovers SET file_count=? WHERE id=?", (count, handover_id))
        self._set(handover_id, status="queued", error="", step="", progress="{}")
        self.start()
        return self._public(self.get(handover_id))

    def stop(self, handover_id, user):
        item = self.require(handover_id, user)
        if item["status"] not in ("queued", "running"):
            raise HandoverError("沒有在分析。", 409)
        with self._lock:
            self._stop.add(int(handover_id))
        if item["status"] == "queued":
            self._set(handover_id, status="stopped")
        return {"status": "ok"}

    def delete(self, handover_id, user):
        item = self.require(handover_id, user)
        if item["owner_id"] != user["id"] and user["role"] != "admin":
            raise HandoverError("只有建立這份交接的人或管理員可以刪除。", 403)
        with self._lock:
            self._stop.add(int(handover_id))
        with self._conn() as conn:
            conn.execute("DELETE FROM handovers WHERE id=?", (handover_id,))
            conn.execute("DELETE FROM handover_attempts WHERE handover_id=?", (handover_id,))
        shutil.rmtree(self.root / str(int(handover_id)), ignore_errors=True)
        log("handover.deleted", handover_id=handover_id, user_id=user["id"])

    # ---------- 讀取 ----------
    def detail(self, handover_id, user):
        item = self._public(self.require(handover_id, user))
        with self._conn() as conn:
            item["files"] = [dict(r) for r in conn.execute("SELECT path, lines, summary, status FROM handover_files WHERE handover_id=? ORDER BY path", (handover_id,))]
            item["docs"] = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM handover_docs WHERE handover_id=?", (handover_id,))}
            item["experiments"] = [dict(r) for r in conn.execute("SELECT * FROM handover_experiments WHERE handover_id=? ORDER BY position, id", (handover_id,))]
            item["question_count"] = conn.execute("SELECT COUNT(*) FROM handover_questions WHERE handover_id=?", (handover_id,)).fetchone()[0]
            item["history"] = [dict(r) for r in conn.execute("""SELECT id, key, editor_name, created_at FROM handover_doc_history
                WHERE handover_id=? ORDER BY id DESC LIMIT 30""", (handover_id,))]
        item["can_delete"] = item["owner_id"] == user["id"] or user["role"] == "admin"
        return item

    def code_map(self, handover_id, user):
        self.require(handover_id, user)
        with self._conn() as conn:
            row = conn.execute("SELECT content FROM handover_docs WHERE handover_id=? AND key='map'", (handover_id,)).fetchone()
            graph = conn.execute("SELECT content FROM handover_docs WHERE handover_id=? AND key='graph'", (handover_id,)).fetchone()
        return {"map": row["content"] if row else "", "graph": graph["content"] if graph else ""}

    # ---------- 修改 ----------
    def save_doc(self, handover_id, key, content, user):
        self.require(handover_id, user)
        if key not in DOC_KEYS:
            raise HandoverError("這段內容不能修改。")
        content = (content or "").strip()
        if not content or len(content) > 60000:
            raise HandoverError("內容須為 1～60000 個字。")
        with self._conn() as conn:
            old = conn.execute("SELECT content, edited_by_name FROM handover_docs WHERE handover_id=? AND key=?", (handover_id, key)).fetchone()
            if old:
                if old["content"] == content:
                    raise HandoverError("沒有任何變更。")
                conn.execute("INSERT INTO handover_doc_history (handover_id, key, content, editor_name, created_at) VALUES (?,?,?,?,?)",
                             (handover_id, key, old["content"], old["edited_by_name"] or "AI", _now()))
            conn.execute("""INSERT INTO handover_docs (handover_id, key, content, edited_by, edited_by_name, updated_at) VALUES (?,?,?,?,?,?)
                ON CONFLICT(handover_id, key) DO UPDATE SET content=excluded.content, edited_by=excluded.edited_by,
                edited_by_name=excluded.edited_by_name, updated_at=excluded.updated_at""", (handover_id, key, content, user["id"], _name(user), _now()))
        log("handover.doc_edited", handover_id=handover_id, key=key, user_id=user["id"])
        return self.detail(handover_id, user)["docs"][key]

    def history_item(self, handover_id, history_id, user):
        self.require(handover_id, user)
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM handover_doc_history WHERE id=? AND handover_id=?", (history_id, handover_id)).fetchone()
        if not row:
            raise HandoverError("找不到這筆紀錄。", 404)
        return dict(row)

    EXP_FIELDS = ("label", "content", "script", "config", "data", "how", "status")

    def save_experiment(self, handover_id, data, user, experiment_id=None):
        self.require(handover_id, user)
        fields = {k: " ".join(str(data.get(k) or "").split())[:500] if k != "how" else str(data.get(k) or "").strip()[:3000]
                  for k in self.EXP_FIELDS if k in data}
        if "status" in fields and fields["status"] not in ("ai", "confirmed", "missing"):
            raise HandoverError("狀態無效。")
        if experiment_id is None and not fields.get("label"):
            raise HandoverError("請填寫論文位置，例如「表 3」。")
        now = _now()
        with self._conn() as conn:
            if experiment_id is None:
                pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM handover_experiments WHERE handover_id=?", (handover_id,)).fetchone()[0]
                fields.setdefault("status", "confirmed")
                cols = list(fields)
                experiment_id = conn.execute(f"""INSERT INTO handover_experiments (handover_id, position, {','.join(cols)}, updated_by_name, updated_at)
                    VALUES (?,?,{','.join('?' * len(cols))},?,?)""", (handover_id, pos, *fields.values(), _name(user), now)).lastrowid
            else:
                if not fields:
                    raise HandoverError("沒有任何變更。")
                changed = conn.execute(f"UPDATE handover_experiments SET {', '.join(f'{k}=?' for k in fields)}, updated_by_name=?, updated_at=? WHERE id=? AND handover_id=?",
                                       (*fields.values(), _name(user), now, experiment_id, handover_id)).rowcount
                if not changed:
                    raise HandoverError("找不到這一列。", 404)
            return dict(conn.execute("SELECT * FROM handover_experiments WHERE id=?", (experiment_id,)).fetchone())

    def delete_experiment(self, handover_id, experiment_id, user):
        self.require(handover_id, user)
        with self._conn() as conn:
            if not conn.execute("DELETE FROM handover_experiments WHERE id=? AND handover_id=?", (experiment_id, handover_id)).rowcount:
                raise HandoverError("找不到這一列。", 404)

    # ---------- 題目與測驗 ----------
    @staticmethod
    def _q(row):
        item = dict(row)
        try:
            item["options"] = json.loads(item.get("options") or "[]")
        except json.JSONDecodeError:
            item["options"] = []
        return item

    def questions(self, handover_id, user):
        self.require(handover_id, user)
        with self._conn() as conn:
            qs = [self._q(r) for r in conn.execute("SELECT * FROM handover_questions WHERE handover_id=? ORDER BY position, id", (handover_id,))]
            attempts = [dict(r) for r in conn.execute("""SELECT id, question_id, user_id, user_name, answer, correct, feedback, created_at
                FROM handover_attempts WHERE handover_id=? ORDER BY id DESC LIMIT 500""", (handover_id,))]
        return {"questions": qs, "attempts": attempts}

    @staticmethod
    def _clean_question(data, partial):
        fields = {}
        for key, limit in (("module", 80), ("question", 500), ("answer", 2000), ("source", 1000)):
            if key in data and data[key] is not None:
                fields[key] = str(data[key]).strip()[:limit]
        if "options" in data and data["options"] is not None:
            options = [" ".join(str(o).split())[:300] for o in data["options"]]
            if len(options) != 4 or not all(options) or len(set(options)) != 4:
                raise HandoverError("選項須為 4 個不重複、不空白的答案。")
            fields["options"] = json.dumps(options, ensure_ascii=False)
        if "correct" in data and data["correct"] is not None:
            if isinstance(data["correct"], bool) or not isinstance(data["correct"], int) or not 0 <= data["correct"] <= 3:
                raise HandoverError("正確答案須為第 1～4 個選項之一。")
            fields["correct"] = data["correct"]
        if not partial and not (fields.get("question") and "options" in fields and "correct" in fields):
            raise HandoverError("請填寫題目、4 個選項，並選出正確答案。")
        if "question" in fields and not fields["question"]:
            raise HandoverError("題目不能空白。")
        return fields

    def save_question(self, handover_id, data, user, question_id=None):
        self.require(handover_id, user)
        fields = self._clean_question(data, partial=question_id is not None)
        now = _now()
        with self._conn() as conn:
            if question_id is None:
                pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM handover_questions WHERE handover_id=?", (handover_id,)).fetchone()[0]
                fields.setdefault("answer", "")
                cols = list(fields)
                question_id = conn.execute(f"""INSERT INTO handover_questions (handover_id, position, {','.join(cols)}, updated_by_name, updated_at)
                    VALUES (?,?,{','.join('?' * len(cols))},?,?)""", (handover_id, pos, *fields.values(), _name(user), now)).lastrowid
            else:
                if not fields:
                    raise HandoverError("沒有任何變更。")
                if not conn.execute(f"UPDATE handover_questions SET {', '.join(f'{k}=?' for k in fields)}, updated_by_name=?, updated_at=? WHERE id=? AND handover_id=?",
                                    (*fields.values(), _name(user), now, question_id, handover_id)).rowcount:
                    raise HandoverError("找不到這一題。", 404)
            return self._q(conn.execute("SELECT * FROM handover_questions WHERE id=?", (question_id,)).fetchone())

    def delete_question(self, handover_id, question_id, user):
        self.require(handover_id, user)
        with self._conn() as conn:
            if not conn.execute("DELETE FROM handover_questions WHERE id=? AND handover_id=?", (question_id, handover_id)).rowcount:
                raise HandoverError("找不到這一題。", 404)

    def grade(self, handover_id, question_id, choice, user):
        """選擇題直接比對正確選項，不經 AI；作答紀錄所有成員都看得到。"""
        self.require(handover_id, user)
        if isinstance(choice, bool) or not isinstance(choice, int) or not 0 <= choice <= 3:
            raise HandoverError("請選擇一個答案。")
        with self._conn() as conn:
            q = conn.execute("SELECT * FROM handover_questions WHERE id=? AND handover_id=?", (question_id, handover_id)).fetchone()
            if not q:
                raise HandoverError("找不到這一題。", 404)
            q = self._q(q)
            if len(q["options"]) != 4:
                raise HandoverError("這一題還沒有選項，請先在「管理題目」補上。")
            correct = choice == q["correct"]
            conn.execute("""INSERT INTO handover_attempts (handover_id, question_id, user_id, user_name, question, answer, correct, feedback, created_at)
                VALUES (?,?,?,?,?,?,?,?,?)""", (handover_id, question_id, user["id"], _name(user), q["question"], q["options"][choice], int(correct), q["answer"], _now()))
        return {"correct": correct, "correct_index": q["correct"], "explanation": q["answer"], "source": q["source"]}

    # ---------------------------------------------------------------- 背景分析
    def _set(self, handover_id, **fields):
        fields["updated_at"] = _now()
        with self._conn() as conn:
            conn.execute(f"UPDATE handovers SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), handover_id))

    def _progress(self, handover_id, step, done=None, total=None, note=""):
        self._check(handover_id)
        with self._conn() as conn:
            row = conn.execute("SELECT progress FROM handovers WHERE id=?", (handover_id,)).fetchone()
            prog = json.loads(row["progress"] or "{}") if row else {}
        prog[step] = {"done": done, "total": total, "note": note}
        self._set(handover_id, step=step, progress=json.dumps(prog, ensure_ascii=False))

    def _check(self, handover_id):
        with self._lock:
            if int(handover_id) in self._stop:
                raise Stopped()
        if not self.get(handover_id):
            raise Stopped()

    def _doc(self, conn, handover_id, key, content):
        """AI 寫的內容；若有人改過就不覆蓋（重新分析也保留人的修改）。"""
        row = conn.execute("SELECT edited_by FROM handover_docs WHERE handover_id=? AND key=?", (handover_id, key)).fetchone()
        if row and row["edited_by"]:
            return
        conn.execute("""INSERT INTO handover_docs (handover_id, key, content, updated_at) VALUES (?,?,?,?)
            ON CONFLICT(handover_id, key) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at""", (handover_id, key, content, _now()))

    def _get_doc(self, handover_id, key):
        with self._conn() as conn:
            row = conn.execute("SELECT content FROM handover_docs WHERE handover_id=? AND key=?", (handover_id, key)).fetchone()
        return row["content"] if row else ""

    def start(self):
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._loop, name="handover-worker", daemon=True)
            self._worker.start()

    def resume(self):
        """伺服器重啟後，把中斷的分析接著做。"""
        with self._conn() as conn:
            conn.execute("UPDATE handovers SET status='queued' WHERE status='running'")
            pending = conn.execute("SELECT COUNT(*) FROM handovers WHERE status='queued'").fetchone()[0]
        if pending:
            self.start()

    def _loop(self):
        while True:
            with self._conn() as conn:
                row = conn.execute("SELECT id FROM handovers WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:
                return
            self.run(row["id"])

    def run(self, handover_id):
        with self._lock:
            self._stop.discard(int(handover_id))
        self._set(handover_id, status="running", error="", model=DEFAULT_MODEL)
        log("handover.started", handover_id=handover_id)
        item = self.get(handover_id)
        try:
            self._step_map(handover_id)
            self._step_open(handover_id)
            self._step_files(handover_id)
            self._step_modules(handover_id)
            self._step_arch(handover_id)
            if item["kind"] == "paper":
                self._step_experiments(handover_id)
            self._step_questions(handover_id)
            self._set(handover_id, status="done", step="", finished_at=_now())
            log("handover.done", handover_id=handover_id)
            self._notify(item, "交接分析完成", f"「{item['name']}」已分析完成，可以開始閱讀與測驗。")
        except Stopped:
            if self.get(handover_id):
                self._set(handover_id, status="stopped")
            log("handover.stopped", handover_id=handover_id)
        except Exception as error:
            log("handover.failed", level=40, exc_info=True, handover_id=handover_id)
            if self.get(handover_id):
                self._set(handover_id, status="failed", error=str(error)[:500])
                self._notify(item, "交接分析失敗", f"「{item['name']}」分析中斷：{str(error)[:120]}。可以按「重新分析」從中斷處繼續。")
        finally:
            with self._lock:
                self._stop.discard(int(handover_id))

    @staticmethod
    def _notify(item, title, body):
        try:
            from app.storage.notifications import notify
            notify(item["owner_id"], "system", title, body, f"handover:{item['id']}")
        except Exception:
            log("handover.notify_failed", level=30, exc_info=True)

    def _files(self, handover_id):
        root = self.code_dir(handover_id)
        return [p for p in sorted(root.rglob("*")) if p.is_file()]

    @staticmethod
    def _cells(path):
        """notebook 的程式格與說明格（不含執行結果）；不是合法 notebook 就回 None。"""
        try:
            nb = json.loads(path.read_bytes())
            cells = []
            for index, cell in enumerate(nb.get("cells", []), 1):
                source = cell.get("source") or ""
                source = "".join(source) if isinstance(source, list) else str(source)
                if source.strip():
                    cells.append((index, cell.get("cell_type", "code"), source))
            return cells
        except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
            return None

    @classmethod
    def _read(cls, path):
        if path.suffix.lower() == ".ipynb":
            cells = cls._cells(path)
            if cells is not None:
                return "\n\n".join(f"# ===== cell {i}（{'程式' if kind == 'code' else '說明'}）=====\n{src}" for i, kind, src in cells)
        return path.read_bytes().decode("utf-8-sig", errors="replace")

    def _rel(self, handover_id, path):
        return path.relative_to(self.code_dir(handover_id)).as_posix()

    # ---------- 專案事實（程式直接解析，不經 AI；後面每一步都帶著它，避免模型亂猜） ----------
    def _facts(self, handover_id):
        files = self._files(handover_id)
        rels = [self._rel(handover_id, p) for p in files]
        modules = {}  # Python 模組名稱 → 檔案
        for rel in rels:
            if rel.endswith(".py"):
                name = rel[:-3].replace("/", ".")
                modules[name[:-9] if name.endswith(".__init__") else name] = rel
        info = {}
        for p, rel in zip(files, rels):
            entry = {"rel": rel, "defs": [], "imports": set(), "from": {}, "calls": set(), "entry": False,
                     "env": set(), "notebook": rel.endswith(".ipynb"), "cells": 0, "lines": 0}
            sources = []
            if rel.endswith(".py"):
                text = p.read_bytes().decode("utf-8-sig", errors="replace")
                entry["lines"] = text.count("\n") + 1
                sources.append(("", text))
                entry["entry"] = "__main__" in text or p.stem in ("main", "app", "train", "run", "launcher", "manage")
            elif entry["notebook"]:
                cells = self._cells(p) or []
                entry["cells"] = sum(1 for _, k, _ in cells if k == "code")
                entry["entry"] = True
                for i, kind, src in cells:
                    if kind == "code":
                        # 拿掉 !pip、%matplotlib 這類 notebook 指令，才能用 Python 解析
                        sources.append((f"cell {i}", "\n".join("" if line.lstrip().startswith(("!", "%")) else line for line in src.splitlines())))
            else:
                entry["lines"] = p.read_bytes().count(b"\n") + 1
            for where, text in sources:
                entry["env"].update(re.findall(r"""(?:getenv|environ(?:\.get)?)\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)""", text))
                entry["env"].update(re.findall(r"""environ\[\s*['"]([A-Za-z_][A-Za-z0-9_]*)""", text))
                try:
                    tree = ast.parse(text)
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node in tree.body or (
                            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(node in getattr(c, "body", []) for c in tree.body if isinstance(c, ast.ClassDef))):
                        doc = (ast.get_docstring(node) or "").strip().splitlines()
                        loc = where or f"L{node.lineno}-{getattr(node, 'end_lineno', node.lineno)}"
                        kind = "class" if isinstance(node, ast.ClassDef) else "def"
                        entry["defs"].append((kind, node.name, loc, doc[0][:80] if doc else ""))
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            entry["imports"].add(alias.name)
                    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                        entry["imports"].add(node.module)
                        entry["from"].setdefault(node.module, set()).update(a.name for a in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.level:
                        base = rel.rsplit("/", 1)[0].replace("/", ".") if "/" in rel else ""
                        mod = ".".join(x for x in (base, node.module or "") if x)
                        entry["imports"].add(mod)
                        entry["from"].setdefault(mod, set()).update(a.name for a in node.names)
                    elif isinstance(node, ast.Call):
                        f = node.func
                        entry["calls"].add(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else "")
            info[rel] = entry
        # 專案內的使用關係與外部套件
        stdlib = set(getattr(sys, "stdlib_module_names", ()))
        packages, used_by = set(), {rel: set() for rel in rels}
        for rel, e in info.items():
            e["uses"] = {}
            project_tops = {m.split(".")[0] for m in modules}
            for mod in e["imports"]:
                names = e["from"].get(mod, set())
                # from tools import utils：utils 是子模組
                for name in names:
                    sub_target = modules.get(f"{mod}.{name}")
                    if sub_target and sub_target != rel:
                        e["uses"].setdefault(sub_target, set())
                target = modules.get(mod)
                if not target:
                    top = mod.split(".")[0]
                    if top and top not in stdlib and top not in project_tops:
                        packages.add(top)
                    continue
                if target == rel:
                    continue
                defined = {d[1] for d in info[target]["defs"]}
                used = {n for n in names if n in defined}
                if not names or used:
                    e["uses"].setdefault(target, set()).update(used)
            for target in e["uses"]:
                used_by[target].add(rel)
        return info, packages, used_by

    def _facts_text(self, handover_id):
        info, packages, used_by = self._facts(handover_id)
        lines = [f"## 專案檔案（共 {len(info)} 個）"]
        for rel, e in info.items():
            head = f"- `{rel}`（notebook，{e['cells']} 個程式格）" if e["notebook"] else f"- `{rel}`（{e['lines']} 行）"
            lines.append(head + ("【可能的入口】" if e["entry"] else ""))
            if e["defs"]:
                lines.append("  定義：" + "；".join(f"{'class ' if k == 'class' else ''}{n}{'' if k == 'class' else '()'} [{loc}]{'：' + d if d else ''}" for k, n, loc, d in e["defs"][:40]))
            if e["uses"]:
                lines.append("  使用專案內：" + "；".join(f"`{t}`" + (f"（{', '.join(sorted(n))}）" if n else "") for t, n in sorted(e["uses"].items())))
            if used_by.get(rel):
                lines.append("  被使用：" + "、".join(f"`{u}`" for u in sorted(used_by[rel])))
            ext = sorted({m.split(".")[0] for m in e["imports"]} & packages)
            if ext:
                lines.append("  外部套件：" + ", ".join(ext))
            if e["env"]:
                lines.append("  讀取的環境變數：" + ", ".join(sorted(e["env"])))
        lines.append("\n## 外部套件（從 import 推得，非 Python 標準庫）\n" + (", ".join(sorted(packages)) or "（無）"))
        entries = [rel for rel, e in info.items() if e["entry"]]
        lines.append("\n## 可能的入口\n" + ("、".join(f"`{r}`" for r in entries) or "（沒有找到 __main__ 或 notebook）"))
        # 檔案層級的關係圖（Mermaid）
        ids = {rel: f"f{i}" for i, rel in enumerate(info)}
        graph = ["graph LR"]
        for rel in info:
            label = rel.replace('"', "'")
            graph.append(f'  {ids[rel]}["{label}"]')
        edges = 0
        for rel, e in info.items():
            for target, names in sorted(e["uses"].items()):
                label = ", ".join(sorted(names))[:40].replace('"', "'").replace("|", "/")
                graph.append(f"  {ids[rel]} -->|{label}| {ids[target]}" if label else f"  {ids[rel]} --> {ids[target]}")
                edges += 1
        return "\n".join(lines), "\n".join(graph), edges, info

    def _check_names(self, handover_id, text):
        """AI 寫的文件裡提到、但專案中不存在的檔案，附在最後提醒讀者。"""
        rels = {self._rel(handover_id, p) for p in self._files(handover_id)}
        names = rels | {r.rsplit("/", 1)[-1] for r in rels}
        mentioned = set(re.findall(r"[\w./-]+\.(?:py|ipynb|js|ts|json|ya?ml|toml|txt|md|cfg|ini|sh|bat|csv)\b", text))
        missing = sorted(m for m in mentioned if m not in names and m.lstrip("./") not in names and not m.startswith("http"))
        if missing:
            text += "\n\n> 自動檢查：上文提到的 " + "、".join(f"`{m}`" for m in missing[:10]) + " 在專案中找不到，可能是 AI 推測的，請交接人確認或修改。"
        return text

    def _entry_text(self, handover_id, info, budget):
        """入口檔案的實際內容（notebook 為程式格與說明格），給寫架構與怎麼打開的步驟看。"""
        parts = []
        for rel, e in sorted(info.items(), key=lambda kv: (not kv[1]["notebook"], kv[0])):
            if not e["entry"] or budget <= 0:
                continue
            text = self._read(self.code_dir(handover_id) / rel)
            if len(text) > budget:
                text = text[:budget] + "\n…（後面省略）"
            budget -= len(text)
            parts.append(f"=== {rel} ===\n{text}")
        return "\n\n".join(parts)

    # 1. 程式地圖與事實清單（不經 AI）
    def _step_map(self, handover_id):
        self._progress(handover_id, "map", note="靜態分析中")
        text, graph, edges, _ = self._facts_text(handover_id)
        with self._conn() as conn:
            for key, value in (("map", text), ("graph", graph)):
                conn.execute("""INSERT INTO handover_docs (handover_id, key, content, updated_at) VALUES (?,?,?,?)
                    ON CONFLICT(handover_id, key) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at""", (handover_id, key, value, _now()))
        self._progress(handover_id, "map", 1, 1, f"{edges} 條檔案之間的使用關係")

    # 2. 怎麼打開：只寫程式與文件中看得到的
    def _step_open(self, handover_id):
        self._progress(handover_id, "open", note="讀取入口、說明文件與設定檔")
        facts, _, _, info = self._facts_text(handover_id)
        files = self._files(handover_id)
        hints = [p for p in files if any(h in p.name.lower() for h in OPEN_HINTS) and p.suffix.lower() not in (".py", ".ipynb")][:8]
        docs = "\n\n".join(f"=== {self._rel(handover_id, p)} ===\n{self._read(p)[:3000]}" for p in hints)
        content = chat(SYSTEM, f"# 專案事實清單\n{facts[:8000]}\n\n# 說明與設定檔\n{docs[:5000] or '（專案中沒有 README 或設定檔）'}\n\n"
            f"# 入口檔案內容\n{self._entry_text(handover_id, info, 8000)}\n\n"
            "請寫一份「怎麼打開」的 Markdown 文件，讓接手的人能把專案跑起來：\n"
            "## 需要的環境與套件\n依事實清單的外部套件列出；有 README 或設定檔才寫版本與安裝指令，沒有就寫「需自行安裝以下套件」。\n"
            "## 怎麼執行\n入口是哪個檔案、怎麼啟動（notebook 就寫依序執行哪些 cell）、執行時的順序。\n"
            "## 執行前要準備的東西\n只列程式中實際讀取的：環境變數、API 金鑰、資料檔路徑、外部服務；沒有就寫「程式中沒有看到」。\n"
            "## 需要向交接人確認\n只放程式與文件中真的看不出來、但跑起來一定需要的事，最多 3 點；沒有就省略這一節。", max_tokens=1800)
        with self._conn() as conn:
            self._doc(conn, handover_id, "open", self._check_names(handover_id, content))
        self._progress(handover_id, "open", 1, 1, f"讀了入口與 {len(hints)} 個說明檔")

    # 3. 逐檔分析：每個檔案做完就存；sha 沒變的沿用
    def _step_files(self, handover_id):
        files = self._files(handover_id)
        facts_text, _, _, info = self._facts_text(handover_id)
        current = {}
        with self._conn() as conn:
            old = {r["path"]: dict(r) for r in conn.execute("SELECT * FROM handover_files WHERE handover_id=?", (handover_id,))}
            for p in files:
                rel, data = self._rel(handover_id, p), p.read_bytes()
                sha = hashlib.sha256(data).hexdigest()
                current[rel] = p
                lines = data.count(b"\n") + 1 if not rel.endswith(".ipynb") else self._read(p).count("\n") + 1
                if rel in old and old[rel]["sha"] == sha and old[rel]["status"] == "done":
                    continue
                conn.execute("""INSERT INTO handover_files (handover_id, path, sha, lines, status) VALUES (?,?,?,?, 'pending')
                    ON CONFLICT(handover_id, path) DO UPDATE SET sha=excluded.sha, lines=excluded.lines, status='pending', summary=''""",
                             (handover_id, rel, sha, lines))
            for rel in set(old) - set(current):
                conn.execute("DELETE FROM handover_files WHERE handover_id=? AND path=?", (handover_id, rel))
        total = len(files)
        blocks = {b.split("`")[1]: b for b in re.split(r"\n(?=- `)", facts_text.split("\n## 外部套件")[0]) if b.startswith("- `")}
        while True:
            with self._conn() as conn:
                done = conn.execute("SELECT COUNT(*) FROM handover_files WHERE handover_id=? AND status='done'", (handover_id,)).fetchone()[0]
                row = conn.execute("SELECT path FROM handover_files WHERE handover_id=? AND status<>'done' ORDER BY path LIMIT 1", (handover_id,)).fetchone()
            if not row:
                self._progress(handover_id, "files", total, total, "")
                return
            rel = row["path"]
            self._progress(handover_id, "files", done, total, rel)
            summary = self._summarize(rel, self._read(current[rel]), blocks.get(rel, ""), rel.endswith(".ipynb"))
            with self._conn() as conn:
                conn.execute("UPDATE handover_files SET summary=?, status='done' WHERE handover_id=? AND path=?", (summary, handover_id, rel))

    FILE_FORMAT = ("請照這個格式寫（Markdown），每一項都要根據程式內容寫出具體做了什麼：\n"
                   "**用途**：這個檔案在專案中負責什麼（一兩句）。\n"
                   "**輸入**：它讀進什麼（參數、檔案、使用者輸入、環境變數、API 回應等）；沒有就寫「無」。\n"
                   "**輸出**：它產生什麼（回傳值、寫出的檔案、印出的結果、呼叫的外部服務）；沒有就寫「無」。\n"
                   "**主要內容**：\n- `函式或類別名稱`（位置）：做什麼、怎麼做（一句）\n"
                   "**與其他檔案的關係**：依事實清單寫它用了誰、被誰用。")

    def _summarize(self, rel, text, facts, notebook):
        numbered = text if notebook else "\n".join(f"{i:>5}| {line}" for i, line in enumerate(text.splitlines(), 1))
        what = "notebook（只含程式格與說明格；請依 cell 順序說明執行流程，位置寫 cell 編號）" if notebook else "檔案"
        ask = f"請說明{what} `{rel}`。\n\n事實清單中這個檔案的資料：\n{facts or '（無）'}\n\n{self.FILE_FORMAT}"
        if notebook:
            ask += "\n**執行流程**：依 cell 順序，用條列寫出每一段在做什麼。"
        if len(numbered) <= CHUNK_CHARS:
            return chat(SYSTEM, f"{ask}\n\n```\n{numbered}\n```", max_tokens=1500)
        notes, chunk, size, part = [], [], 0, 0
        lines = numbered.splitlines()
        for index, line in enumerate(lines):
            chunk.append(line)
            size += len(line) + 1
            if size >= CHUNK_CHARS or index == len(lines) - 1:
                part += 1
                notes.append(chat(SYSTEM, f"這是 `{rel}` 的第 {part} 段。請條列這段裡每個函式、類別或 cell 實際做了什麼（附位置），不要寫空泛的描述。\n\n```\n{chr(10).join(chunk)}\n```", max_tokens=900))
                chunk, size = [], 0
        joined = "\n\n".join(f"第 {i} 段：\n{n}" for i, n in enumerate(notes, 1))
        return chat(SYSTEM, f"{ask}\n\n以下是這個{what}逐段的說明：\n{joined[:CHUNK_CHARS * 2]}", max_tokens=1500)

    def _module_of(self, rel):
        parts = rel.split("/")
        return parts[0] + "/" if len(parts) > 1 else "（根目錄）"

    # 4. 模組整理
    def _step_modules(self, handover_id):
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute("SELECT path, summary FROM handover_files WHERE handover_id=? ORDER BY path", (handover_id,))]
        groups = {}
        for r in rows:
            groups.setdefault(self._module_of(r["path"]), []).append(r)
        final = {}
        for name, items in groups.items():
            if len(items) > 12 and name != "（根目錄）":
                for r in items:
                    parts = r["path"].split("/")
                    final.setdefault("/".join(parts[:2]) + "/" if len(parts) > 2 else name, []).append(r)
            else:
                final[name] = items
        facts, _, _, _ = self._facts_text(handover_id)
        sections = []
        for index, (name, items) in enumerate(sorted(final.items()), 1):
            self._progress(handover_id, "modules", index - 1, len(final), name)
            listing = "\n\n".join(f"### `{r['path']}`\n{r['summary']}" for r in items)
            text = chat(SYSTEM, f"# 專案事實清單\n{facts[:6000]}\n\n# 模組 `{name}` 底下每個檔案的分析\n{listing[:CHUNK_CHARS]}\n\n"
                "請用 Markdown 寫這個模組的說明，格式固定：\n"
                f"## {name}\n**用途**：一兩句說明這個模組在整個專案中負責什麼。\n\n"
                "**主要功能**：\n- 功能：做什麼、怎麼做（相關檔案與函式）\n\n"
                "**資料進出**：這個模組接收什麼、產出什麼。\n\n**與其他模組的關係**：依事實清單寫誰用它、它用誰。", max_tokens=1200)
            if not text.lstrip().startswith("#"):
                text = f"## {name}\n{text}"
            sections.append(text.strip())
        with self._conn() as conn:
            self._doc(conn, handover_id, "modules", self._check_names(handover_id, "\n\n".join(sections)))
        self._progress(handover_id, "modules", len(final), len(final), f"{len(final)} 個模組")

    # 5. 架構與運作邏輯：帶著事實清單與入口的實際程式，照實際流程寫
    def _step_arch(self, handover_id):
        self._progress(handover_id, "arch", note="整理整體架構")
        facts, _, _, info = self._facts_text(handover_id)
        modules = self._get_doc(handover_id, "modules")
        content = chat(SYSTEM, f"# 專案事實清單\n{facts[:9000]}\n\n# 入口檔案的實際內容\n{self._entry_text(handover_id, info, 9000)}\n\n"
            f"# 各模組說明\n{modules[:9000]}\n\n"
            "請寫「架構與運作邏輯」的 Markdown 文件，讀者是要接手的學生，指導教授會用這份文件檢查他是否理解專案：\n"
            "## 這個專案在做什麼\n要解決什麼問題、最後產出什麼（兩三句）。\n"
            "## 核心概念\n理解這個專案必須懂的關鍵想法或方法（例如用了什麼技術、資料怎麼表示、決策怎麼做），每點說明它在專案中怎麼實現（附檔案與函式）。\n"
            "## 實際執行流程\n從入口開始，照程式實際的執行順序，用編號步驟寫出每一步做了什麼、呼叫了哪個檔案的哪個函式、資料怎麼傳下去。\n"
            "## 模組分工\n每個模組一行：在整體中的角色。\n"
            "## 需要向交接人確認\n只放程式中真的看不出來的事，最多 3 點；沒有就省略。\n"
            "不要在流程或表格中寫「不確定」「可能」，程式裡看得到的就直接寫。", max_tokens=2500)
        with self._conn() as conn:
            self._doc(conn, handover_id, "arch", self._check_names(handover_id, content))
        self._progress(handover_id, "arch", 1, 1, "")

    # 6. 實驗與程式對照（論文）
    def _step_experiments(self, handover_id):
        self._progress(handover_id, "experiments", note="讀取論文")
        with self._conn() as conn:
            if conn.execute("SELECT COUNT(*) FROM handover_experiments WHERE handover_id=? AND status<>'ai'", (handover_id,)).fetchone()[0]:
                # 有人確認或手動加過，就不再讓 AI 重寫，只清掉舊的 AI 推測後補上新的
                pass
            conn.execute("DELETE FROM handover_experiments WHERE handover_id=? AND status='ai'", (handover_id,))
            kept = {r["label"] for r in conn.execute("SELECT label FROM handover_experiments WHERE handover_id=?", (handover_id,))}
        from app.storage.document_import import extract_text
        try:
            text, _ = extract_text(self.pdf_path(handover_id).read_bytes(), "paper.pdf")
        except Exception as error:
            raise RuntimeError(f"無法讀取論文 PDF：{error}")
        # 只取提到表、圖、實驗的段落，避免整本論文塞不進去
        keep = [line for line in text.splitlines() if re.search(r"(表|圖|Table|Fig|Figure|實驗|experiment|Experiment)\s*[\d一二三四五六七八九十]", line)]
        excerpt = "\n".join(keep)[:CHUNK_CHARS] or text[:CHUNK_CHARS]
        found = chat_json(SYSTEM, f"以下是論文中提到表、圖與實驗的段落：\n{excerpt}\n\n"
            '請列出論文中呈現實驗結果的表與圖，只輸出 JSON：{"items": [{"label": "表 3", "content": "這張表比較什麼"}]}，最多 15 項。', max_tokens=1200)
        items = [i for i in (found.get("items") if isinstance(found, dict) else found) or [] if isinstance(i, dict) and i.get("label")][:15]
        with self._conn() as conn:
            files = "\n".join(f"- `{r['path']}`：{r['summary'][:200]}" for r in conn.execute(
                "SELECT path, summary FROM handover_files WHERE handover_id=? ORDER BY path", (handover_id,)))
        how = self._get_doc(handover_id, "open")[:3000]
        for index, exp in enumerate(items, 1):
            label = str(exp["label"])[:60]
            if label in kept:
                continue
            self._progress(handover_id, "experiments", index - 1, len(items), label)
            guess = chat_json(SYSTEM, f"論文中的「{label}」：{exp.get('content', '')}\n\n專案檔案說明：\n{files[:CHUNK_CHARS]}\n\n怎麼執行：\n{how}\n\n"
                "請推測這個結果是由哪支程式、哪個設定檔、哪份資料產生的，以及如何重現。找不到就留空字串。只輸出 JSON："
                '{"script": "", "config": "", "data": "", "how": "重現步驟", "found": true 或 false}', max_tokens=600)
            found_code = bool(guess.get("found")) and bool(guess.get("script"))
            with self._conn() as conn:
                conn.execute("""INSERT INTO handover_experiments (handover_id, position, label, content, script, config, data, how, status, updated_by_name, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (handover_id, index, label, str(exp.get("content", ""))[:500], str(guess.get("script", ""))[:500],
                    str(guess.get("config", ""))[:500], str(guess.get("data", ""))[:500], str(guess.get("how", ""))[:3000],
                    "ai" if found_code else "missing", "AI", _now()))
        self._progress(handover_id, "experiments", len(items), len(items), f"{len(items)} 張表與圖")

    # 7. 出題：指導教授角度的四選一，答案必須能在統整文件中找到
    def _step_questions(self, handover_id):
        self._progress(handover_id, "questions", note="依統整文件出題")
        with self._conn() as conn:
            if conn.execute("SELECT COUNT(*) FROM handover_questions WHERE handover_id=? AND updated_by_name<>'AI' AND options<>'[]'", (handover_id,)).fetchone()[0]:
                self._progress(handover_id, "questions", 1, 1, "已有人修改過題目，保留原題")
                return
        docs = "\n\n".join(f"# {title}\n{self._get_doc(handover_id, key)}" for key, title in (("arch", "架構與運作邏輯"), ("modules", "模組說明"), ("open", "怎麼打開")))
        normalized_docs = _norm(docs)
        kept, seen = [], set()
        for attempt in range(2):
            result = chat_json(SYSTEM + "\n你現在是指導教授，要檢查接手的學生是否真的理解這個專案的概念，而不是背檔名。",
                f"以下是專案的統整文件：\n{docs[:CHUNK_CHARS + 4000]}\n\n請出 {QUESTION_COUNT + 4} 題四選一的選擇題，規則：\n"
                "1. 題目要檢查概念理解，涵蓋：專案目的與要解決的問題、核心概念或方法、完整的執行與資料流程、模組在整體中的角色與互動、"
                "為什麼這樣設計、修改或擴充情境（例如要新增某功能該改哪裡、怎麼接進流程）。\n"
                "2. 不要出記憶題：不要問檔名拼字、行數、參數數值、函式回傳值的細節。\n"
                "3. 四個選項長度相近，錯誤選項要是合理的常見誤解，不能一看就知道錯；不要用「以上皆是」「以上皆非」。\n"
                "4. 正確答案必須完全根據上面的文件；source 欄位逐字複製文件中支持正確答案的一句或一段原文；explanation 說明為什麼正確、其他選項錯在哪。\n"
                '只輸出 JSON：{"questions": [{"topic": "目的／核心概念／流程／模組互動／設計理由／修改情境", "question": "", '
                '"options": ["", "", "", ""], "correct": 正確選項的索引 0-3, "explanation": "", "source": "文件原文"}]}', max_tokens=4000)
            raw = result.get("questions") if isinstance(result, dict) else result
            for q in raw or []:
                if not isinstance(q, dict) or not q.get("question"):
                    continue
                options = [" ".join(str(o).split()) for o in q.get("options") or []]
                correct = q.get("correct")
                if isinstance(correct, str) and correct.strip().upper() in "ABCD" and correct.strip():
                    correct = "ABCD".index(correct.strip().upper())
                if len(options) != 4 or not all(options) or len(set(options)) != 4 or not isinstance(correct, int) or not 0 <= correct <= 3:
                    continue
                source = str(q.get("source") or "")
                if len(_norm(source)) < 6 or _norm(source) not in normalized_docs:
                    continue  # 出處不在文件裡，代表答案不是從文件來的
                key = _norm(q["question"])
                if key in seen:
                    continue
                seen.add(key)
                answer = options[correct]
                random.shuffle(options)  # 模型常把正確答案放第一個，打亂順序
                kept.append({**q, "options": options, "correct": options.index(answer)})
                if len(kept) == QUESTION_COUNT:
                    break
            if len(kept) >= QUESTION_COUNT:
                break
        if not kept:
            raise RuntimeError("沒有產生出答案能在文件中找到的題目；可以重新分析，或在「測驗」頁手動新增題目。")
        now = _now()
        with self._conn() as conn:
            conn.execute("DELETE FROM handover_questions WHERE handover_id=?", (handover_id,))
            for index, q in enumerate(kept, 1):
                conn.execute("""INSERT INTO handover_questions (handover_id, position, module, question, answer, source, options, correct, updated_by_name, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,'AI',?)""", (handover_id, index, str(q.get("topic", ""))[:80], str(q["question"])[:500],
                    str(q.get("explanation", ""))[:2000], source_text(q), json.dumps(q["options"], ensure_ascii=False), q["correct"], now))
        self._progress(handover_id, "questions", len(kept), len(kept), f"{len(kept)} 題")


def source_text(q):
    return str(q.get("source", ""))[:1000]


handover_manager = HandoverManager()
