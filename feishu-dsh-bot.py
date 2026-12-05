#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书 × DSH 多机器人工作台（单文件）

你面对的是 w bot（管理台）；它维护一组「工作机器人」，每个有独立的
DSH home / workspace / 会话 / 状态。回复编号即可进入某个机器人对话，
/back 回到管理台。

飞书配置
--------
1) 企业自建应用 + 机器人能力
2) 权限：im:message、im:message:send_as_bot、im:resource
3) 事件订阅：im.message.receive_v1，接收方式选「长连接」
4) 发布版本，可用范围包含自己

依赖
----
    python3 -m pip install lark-oapi faster-whisper

环境变量（可写在同目录 .env）
---------------------------
    FEISHU_APP_ID / FEISHU_APP_SECRET
    DEEPSEEK_API_KEY          # headless 调模型用
    FSBOT_HOME=~/.feishu-dsh-bot
    FSBOT_WHITELIST=ou_xxx,ou_yyy
    FSBOT_PUSH_CHAT=oc_xxx    # 主动推送默认目标（push.py 用）
    FSBOT_WHISPER_MODEL=small # 语音转写模型
    DSH_BIN=~/.local/dsh/bin/dsh

命令
----
    /bots            列出所有机器人
    1 / 进入 1        进入 1 号机器人
    /back            回到管理台
    /new 名称         新建一个机器人
    /del 1           删除 1 号机器人
    /reset           当前机器人开新会话
    /help            帮助
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

def _ensure_ca_bundle() -> None:
    """macOS 上 Python 可能没有 CA 包，导致所有 HTTPS 失败。"""
    if os.environ.get("SSL_CERT_FILE") and os.environ.get("REQUESTS_CA_BUNDLE"):
        return
    cands = []
    try:
        import certifi
        cands.append(certifi.where())
    except ImportError:
        pass
    cands += ["/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"]
    for path in cands:
        if path and os.path.isfile(path):
            os.environ.setdefault("SSL_CERT_FILE", path)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", path)
            os.environ.setdefault("CURL_CA_BUNDLE", path)
            return


_ensure_ca_bundle()

try:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import (
        CreateMessageRequest,
        CreateMessageRequestBody,
        GetMessageResourceRequest,
        PatchMessageRequest,
        PatchMessageRequestBody,
        P2ImMessageReceiveV1,
    )
    LARK_OK = True
except ImportError:  # pragma: no cover
    LARK_OK = False


def _load_dotenv() -> None:
    path = Path(__file__).with_name(".env")
    if not path.exists():
        return
    for raw in path.read_text("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


_load_dotenv()

APP_ID = os.environ.get("FEISHU_APP_ID", "").strip()
APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "").strip()
_LOCAL_DSH = Path.home() / ".local/dsh/bin/dsh"
DSH_BIN = os.environ.get("DSH_BIN") or (str(_LOCAL_DSH) if _LOCAL_DSH.exists() else "dsh")
MOCK = os.environ.get("FSBOT_MOCK") == "1"
TIMEOUT = int(os.environ.get("FSBOT_TIMEOUT", "600"))
WHISPER_MODEL = os.environ.get("FSBOT_WHISPER_MODEL", "small")
WHITELIST = {x.strip() for x in os.environ.get("FSBOT_WHITELIST", "").split(",") if x.strip()}

ROOT = Path(os.environ.get("FSBOT_HOME", "~/.feishu-dsh-bot")).expanduser()
USERS = ROOT / "users"
WHISPER_DIR = ROOT / "models"
STATE_FILE = ROOT / "state.json"

MAX_WORKERS = 4
CARD_THROTTLE = 1.2
MAX_CARD_CHARS = 3000
MAX_BOTS = 8

try:
    ROOT.mkdir(parents=True, exist_ok=True)
    USERS.mkdir(parents=True, exist_ok=True)
except OSError:
    pass


# --------------------------------------------------------------------------- 状态
class Store:
    """users.<uid>.bots.<bot_id> = {name, status, task, updated, session}"""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"users": {}, "seen": []}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text("utf-8")))
            except Exception:
                pass

    def _flush(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), "utf-8")
        tmp.replace(self.path)

    def _user(self, uid: str) -> dict:
        users = self.data.setdefault("users", {})
        return users.setdefault(uid, {"current": None, "bots": {}})

    def bots(self, uid: str) -> dict:
        with self.lock:
            return dict(self._user(uid)["bots"])

    def current(self, uid: str):
        with self.lock:
            return self._user(uid).get("current")

    def set_current(self, uid: str, bot_id):
        with self.lock:
            self._user(uid)["current"] = bot_id
            self._flush()

    def create_bot(self, uid: str, name: str) -> str:
        with self.lock:
            user = self._user(uid)
            n = 1
            while f"bot{n}" in user["bots"]:
                n += 1
            bot_id = f"bot{n}"
            user["bots"][bot_id] = {
                "name": name or f"机器人{n}",
                "status": "空闲",
                "task": "",
                "updated": time.time(),
                "session": "",
            }
            user["current"] = bot_id
            self._flush()
            return bot_id

    def delete_bot(self, uid: str, bot_id: str) -> bool:
        with self.lock:
            user = self._user(uid)
            if bot_id not in user["bots"]:
                return False
            user["bots"].pop(bot_id)
            if user.get("current") == bot_id:
                user["current"] = None
            self._flush()
            return True

    def update_bot(self, uid: str, bot_id: str, **fields) -> None:
        with self.lock:
            user = self._user(uid)
            bot = user["bots"].get(bot_id)
            if not bot:
                return
            bot.update(fields)
            bot["updated"] = time.time()
            self._flush()

    def seen(self, mid: str) -> bool:
        with self.lock:
            if mid in self.data["seen"]:
                return True
            self.data["seen"] = (self.data["seen"] + [mid])[-500:]
            self._flush()
            return False


store = Store(STATE_FILE)
_locks, _guard = {}, threading.Lock()


def bot_lock(uid: str, bot_id: str) -> threading.Lock:
    with _guard:
        return _locks.setdefault(f"{uid}/{bot_id}", threading.Lock())


# --------------------------------------------------------------------------- 飞书
client = lark.Client.builder().app_id(APP_ID).app_secret(APP_SECRET).build() if LARK_OK else None


def _retry(fn, attempts: int = 3, delay: float = 0.8):
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last = exc
            time.sleep(delay * (i + 1))
    print(f"[feishu] 重试失败: {type(last).__name__}: {last}", flush=True)
    return None


def send_text(chat_id: str, text: str) -> None:
    for i in range(0, max(len(text), 1), 3500):
        chunk = text[i:i + 3500] or "（空）"
        body = (CreateMessageRequestBody.builder()
                .receive_id(chat_id).msg_type("text")
                .content(json.dumps({"text": chunk}, ensure_ascii=False)).build())
        req = (CreateMessageRequest.builder()
               .receive_id_type("chat_id").request_body(body).build())
        resp = _retry(lambda: client.im.v1.message.create(req))
        if resp is None or not resp.success():
            print("[send] 发送失败", flush=True)


def send_card(chat_id: str, card: dict) -> str:
    body = (CreateMessageRequestBody.builder()
            .receive_id(chat_id).msg_type("interactive")
            .content(json.dumps(card, ensure_ascii=False)).build())
    req = (CreateMessageRequest.builder()
           .receive_id_type("chat_id").request_body(body).build())
    resp = _retry(lambda: client.im.v1.message.create(req))
    if resp is None or not resp.success():
        print("[card] 创建失败", flush=True)
        return ""
    return (resp.data.message_id if resp.data else "") or ""


def patch_card(message_id: str, card: dict) -> None:
    if not message_id:
        return
    body = PatchMessageRequestBody.builder().content(json.dumps(card, ensure_ascii=False)).build()
    req = PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
    resp = _retry(lambda: client.im.v1.message.patch(req))
    if resp is None or not resp.success():
        print("[card] 更新失败", flush=True)


def download_resource(workspace: Path, msg_type: str, content: dict, message_id: str) -> Path:
    """下载消息里的图片/文件/语音（必须用消息资源接口）。"""
    inbox = workspace / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)

    if msg_type == "image":
        key = content.get("image_key", "")
        rtype = "image"
        path = inbox / f"{uuid.uuid4().hex[:8]}.img"
    else:
        key = content.get("file_key", "")
        rtype = "file"
        raw = content.get("file_name") or ("voice.ogg" if msg_type == "audio" else "upload.bin")
        name = re.sub(r"[^\w.\-\u4e00-\u9fa5]", "_", raw)
        path = inbox / f"{uuid.uuid4().hex[:8]}-{name}"

    if not key:
        raise RuntimeError("消息里没有 file_key/image_key")

    req = (GetMessageResourceRequest.builder()
           .type(rtype).message_id(message_id).file_key(key).build())
    resp = client.im.v1.message_resource.get(req)
    if not resp.success():
        raise RuntimeError(f"下载失败 code={resp.code} msg={resp.msg}")

    data = resp.file.read() if hasattr(resp.file, "read") else resp.file
    if isinstance(data, str):
        data = data.encode()

    # 按魔数修正扩展名（飞书图片实际是 JPEG）
    ext = None
    if data[:3] == b"\xff\xd8\xff":
        ext = ".jpg"
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        ext = ".png"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        ext = ".gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = ".webp"
    elif data[:4] == b"OggS":
        ext = ".ogg"
    if ext and msg_type in ("image", "audio"):
        path = path.with_suffix(ext)
    path.write_bytes(data)
    return path


# --------------------------------------------------------------------------- 语音
_whisper = None


def transcribe(path: Path) -> str:
    global _whisper
    from faster_whisper import WhisperModel

    if _whisper is None:
        WHISPER_DIR.mkdir(parents=True, exist_ok=True)
        print(f"[whisper] loading {WHISPER_MODEL}", flush=True)
        try:
            _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                                    download_root=str(WHISPER_DIR), local_files_only=True)
        except Exception:
            print("[whisper] 本地模型缺失，开始下载…", flush=True)
            _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                                    download_root=str(WHISPER_DIR))
    segments, _ = _whisper.transcribe(str(path), language="zh", vad_filter=True)
    return "".join(s.text for s in segments).strip()


# --------------------------------------------------------------------------- 卡片
def build_card(title: str, body: str, status: str = "", template: str = "blue") -> dict:
    elements = [{"tag": "div", "text": {"tag": "lark_md", "content": body or "…"}}]
    if status:
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": status}]})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "elements": elements,
    }


def md_to_lark(text: str) -> str:
    """把常见 Markdown 压成飞书卡片支持的 lark_md 子集。

    lark_md 支持 **粗体**、*斜体*、~~删除线~~、[链接](url)、`行内代码`，
    但不支持 # 标题、表格、分隔线等，所以这里做一层降级。
    """
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        # 表格分隔行 |---|---|
        if re.match(r"^\|?\s*:?-{3,}", stripped) and "|" in stripped:
            continue
        # 表格行：| a | b | -> a ｜ b
        if stripped.startswith("|") and stripped.count("|") >= 2:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            out.append(" ｜ ".join(c for c in cells if c))
            continue
        # 标题 -> 粗体
        m = re.match(r"^#{1,6}\s+(.*)$", stripped)
        if m:
            out.append(f"**{m.group(1)}**")
            continue
        # 分隔线
        if re.fullmatch(r"-{3,}|\*{3,}|_{3,}", stripped):
            out.append("────────")
            continue
        # 无序列表 -> 圆点
        m = re.match(r"^\s*[-*+]\s+(.*)$", line)
        if m:
            out.append("• " + m.group(1))
            continue
        out.append(line)
    return "\n".join(out)


def clip(text: str, limit: int = MAX_CARD_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "\n\n…（内容过长，完整结果见后续消息）"


# --------------------------------------------------------------------------- DSH
def parse_event(line: str):
    line = line.strip()
    if not line:
        return None
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(ev, dict):
        return None
    return ev.get("type"), ev


def _session_id(ev: dict) -> str:
    sess = ev.get("session")
    if isinstance(sess, dict) and sess.get("sessionId"):
        return sess["sessionId"]
    return ev.get("sessionId") or ""


def _text_of(ev: dict) -> str:
    for key in ("text", "delta", "content"):
        val = ev.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _run_once(home: Path, prompt: str, sid: str, on_update):
    workspace = home / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)

    cmd = [DSH_BIN, "--profile", "headless", "--json",
           "--permission-mode", "workspace-write", "--approval-policy", "never"]
    if sid:
        cmd += ["--session-id", sid]

    env = os.environ.copy()
    env["DSH_HOME"] = str(home)

    err_path = workspace / ".dsh-stderr.log"
    final_text, first_text = "", ""
    with open(err_path, "w", encoding="utf-8") as err_file:
        proc = subprocess.Popen(
            cmd, cwd=str(workspace), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_file,
            text=True, bufsize=1,
        )
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
            deadline = time.time() + TIMEOUT
            for line in proc.stdout:
                if time.time() > deadline:
                    proc.kill()
                    break
                parsed = parse_event(line)
                if not parsed:
                    continue
                kind, ev = parsed
                if kind == "session":
                    new_sid = _session_id(ev)
                    if new_sid and new_sid != sid:
                        on_update("session", {"sessionId": new_sid})
                elif kind == "final":
                    final_text = _text_of(ev) or final_text
                elif kind == "text":
                    first_text = first_text or _text_of(ev)
                    on_update("text", ev)
                elif kind == "tool_call":
                    on_update("tool", ev)
        finally:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()

    err = err_path.read_text("utf-8", errors="replace").strip() if err_path.exists() else ""
    return final_text or first_text, err, proc.returncode


def run_dsh(home: Path, sid: str, prompt: str, on_update) -> str:
    if MOCK:
        on_update("tool", {"name": "mock_tool"})
        time.sleep(0.4)
        on_update("text", {"text": "这是 mock 模式下的模拟回答。"})
        return "这是 mock 模式下的模拟回答。"

    text, err, code = _run_once(home, prompt, sid, on_update)
    if code != 0 and not text and sid:
        text, err, code = _run_once(home, prompt, "", on_update)
    if code != 0 and not text:
        raise RuntimeError(err.splitlines()[-1] if err else f"dsh 退出码 {code}")
    return text or "（DSH 没有返回内容）"


# --------------------------------------------------------------------------- 机器人
def bot_home(uid: str, bot_id: str) -> Path:
    return USERS / uid / "bots" / bot_id


def bots_card(uid: str) -> dict:
    bots = store.bots(uid)
    cur = store.current(uid)
    if not bots:
        return build_card("🤖 w bot · 工作台", "还没有机器人。\n回复 `/new 名称` 新建一个。", "空闲", "grey")
    lines = []
    for i, (bot_id, bot) in enumerate(sorted(bots.items()), start=1):
        mark = "▶" if bot_id == cur else " "
        status = bot.get("status") or "空闲"
        task = (bot.get("task") or "").strip()
        detail = f"\n　{task[:60]}" if task else ""
        lines.append(f"{mark} **{i}. {bot.get('name')}**　`{status}`{detail}")
    lines.append("")
    lines.append("回复编号进入 · `/new 名称` 新建 · `/back` 返回 · `/del 编号` 删除")
    return build_card("🤖 w bot · 工作台", "\n".join(lines), f"共 {len(bots)} 个机器人", "blue")


def resolve_number(uid: str, text: str):
    bots = store.bots(uid)
    ids = sorted(bots.keys())
    if text.isdigit():
        n = int(text)
        if 1 <= n <= len(ids):
            return ids[n - 1]
    return None


# --------------------------------------------------------------------------- 执行
def handle(uid: str, chat_id: str, prompt: str) -> None:
    bot_id = store.current(uid)
    bots = store.bots(uid)
    if not bot_id or bot_id not in bots:
        send_card(chat_id, bots_card(uid))
        return
    bot = bots[bot_id]
    home = bot_home(uid, bot_id)
    session = bot.get("session") or ""

    store.update_bot(uid, bot_id, status="运行中", task=prompt[:80])
    card_id = send_card(chat_id, build_card(f"🤖 {bot['name']}", "已收到，正在处理…", "启动中"))
    last_patch = 0.0
    answer = ""

    def on_update(kind, ev):
        nonlocal last_patch, answer, session
        now = time.time()
        if kind == "session":
            session = ev.get("sessionId") or session
            store.update_bot(uid, bot_id, session=session)
            return
        if now - last_patch < CARD_THROTTLE:
            return
        if kind == "tool":
            tool = ev.get("tool")
            if isinstance(tool, dict):
                name = tool.get("name") or "工具"
            elif isinstance(tool, str):
                name = tool
            else:
                name = ev.get("name") or "工具"
            last_patch = now
            try:
                patch_card(card_id, build_card(f"🤖 {bot['name']} · 执行中",
                                               f"正在调用：`{name}`", "处理中…", "orange"))
            except Exception:
                pass
        elif kind == "text":
            text = _text_of(ev)
            if not text:
                return
            answer = text
            last_patch = now
            try:
                patch_card(card_id, build_card(f"🤖 {bot['name']}", clip(md_to_lark(text)), "生成中…"))
            except Exception:
                pass

    try:
        with bot_lock(uid, bot_id):
            answer = run_dsh(home, session, prompt, on_update)
        store.update_bot(uid, bot_id, status="空闲", task=f"上次：{answer[:50]}")
        rendered = md_to_lark(answer)
        if card_id:
            patch_card(card_id, build_card(f"🤖 {bot['name']}", clip(rendered), "完成", "green"))
        else:
            send_card(chat_id, build_card(f"🤖 {bot['name']}", clip(rendered), "完成", "green"))
        # 超长内容：拆成后续卡片，而不是发纯文本（纯文本会把 markdown 原样显示）
        for i in range(MAX_CARD_CHARS, len(rendered), MAX_CARD_CHARS):
            send_card(chat_id, build_card(f"🤖 {bot['name']} · 续", rendered[i:i + MAX_CARD_CHARS], ""))
    except Exception as exc:
        import traceback
        traceback.print_exc()
        store.update_bot(uid, bot_id, status="出错", task=f"{type(exc).__name__}: {str(exc)[:50]}")
        patch_card(card_id, build_card(f"🤖 {bot['name']} · 失败",
                                       f"执行失败：{type(exc).__name__}: {exc}", "错误", "red"))


def handle_audio(uid: str, chat_id: str, content: dict, message_id: str, extra_text: str) -> None:
    bot_id = store.current(uid) or ""
    try:
        path = download_resource(bot_home(uid, bot_id) / "workspace", "audio", content, message_id)
        send_text(chat_id, "语音已收到，正在转写…")
        prompt = transcribe(path)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        send_text(chat_id, f"语音处理失败：{exc}")
        return
    if not prompt:
        send_text(chat_id, "没听清，能再说一遍或改成文字吗？")
        return
    send_text(chat_id, f"转写结果：{prompt}")
    if extra_text:
        prompt = f"{extra_text}\n\n（语音转写补充：{prompt}）"
    handle(uid, chat_id, prompt)


# --------------------------------------------------------------------------- 消息
def extract_text(message) -> str:
    try:
        return re.sub(r"@_user_\d+", "", json.loads(message.content or "{}").get("text", "")).strip()
    except json.JSONDecodeError:
        return ""


pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="dsh")


def on_message(data: P2ImMessageReceiveV1) -> None:
    try:
        event = data.event
        msg = event.message
        uid = event.sender.sender_id.open_id
        chat_id = msg.chat_id

        if store.seen(msg.message_id):
            return
        if WHITELIST and uid not in WHITELIST:
            send_text(chat_id, "没有使用权限。")
            return

        mtype = getattr(msg, "message_type", None) or getattr(msg, "msg_type", "")
        print(f"[msg] type={mtype} mid={msg.message_id}", flush=True)

        # 首次使用：自动建一个机器人
        if not store.bots(uid):
            store.create_bot(uid, "机器人1")

        text = extract_text(msg) if mtype in ("text", "post") else ""

        # ---- 命令 ----
        if text == "/help":
            send_text(chat_id,
                      "/bots 机器人列表\n1 / 进入 1 进入某个机器人\n/back 回到工作台\n"
                      "/new 名称 新建\n/del 1 删除\n/reset 当前机器人新会话\n"
                      "直接发消息 = 给当前机器人下任务；可发图片、文件、语音。")
            return
        if text in ("/bots", "列表", "/list"):
            send_card(chat_id, bots_card(uid))
            return
        if text == "/back":
            store.set_current(uid, None)
            send_card(chat_id, bots_card(uid))
            return
        if text.startswith("/new"):
            name = text[4:].strip() or f"机器人{len(store.bots(uid)) + 1}"
            if len(store.bots(uid)) >= MAX_BOTS:
                send_text(chat_id, f"最多 {MAX_BOTS} 个机器人。")
                return
            bot_id = store.create_bot(uid, name)
            send_card(chat_id, bots_card(uid))
            send_text(chat_id, f"已创建「{name}」，现在和它对话。")
            return
        if text.startswith("/del"):
            bot_id = resolve_number(uid, text[4:].strip())
            if bot_id:
                name = store.bots(uid)[bot_id]["name"]
                store.delete_bot(uid, bot_id)
                send_text(chat_id, f"已删除「{name}」。")
            else:
                send_text(chat_id, "用法：/del 1")
            send_card(chat_id, bots_card(uid))
            return
        if text == "/reset":
            bot_id = store.current(uid)
            if bot_id:
                store.update_bot(uid, bot_id, session="")
                send_text(chat_id, "当前机器人已开新会话。")
            return
        if text.startswith("进入"):
            bot_id = resolve_number(uid, text[2:].strip())
            if bot_id:
                store.set_current(uid, bot_id)
                send_text(chat_id, f"已进入「{store.bots(uid)[bot_id]['name']}」。回复 /back 返回工作台。")
            else:
                send_text(chat_id, "编号不对，先 /bots 看看。")
            return
        if text.isdigit():
            bot_id = resolve_number(uid, text)
            if bot_id:
                store.set_current(uid, bot_id)
                send_text(chat_id, f"已进入「{store.bots(uid)[bot_id]['name']}」。回复 /back 返回工作台。")
            else:
                send_text(chat_id, "编号不对，先 /bots 看看。")
            return

        # ---- 媒体 ----
        if mtype == "audio":
            try:
                content = json.loads(msg.content or "{}")
            except json.JSONDecodeError:
                content = {}
            pool.submit(handle_audio, uid, chat_id, content, msg.message_id, text)
            return

        prompt = text
        if mtype in ("image", "file"):
            bot_id = store.current(uid)
            if not bot_id:
                send_card(chat_id, bots_card(uid))
                return
            try:
                content = json.loads(msg.content or "{}")
                path = download_resource(bot_home(uid, bot_id) / "workspace", mtype, content, msg.message_id)
                prompt = (f"用户上传了一个{('图片' if mtype == 'image' else '文件')}，"
                          f"已保存到本地：{path}\n请先读取它再回答。\n\n用户消息：{text or '（无文字说明）'}")
            except Exception as exc:
                import traceback
                traceback.print_exc()
                send_text(chat_id, f"接收文件失败：{exc}")
                return

        if not prompt:
            return
        pool.submit(handle, uid, chat_id, prompt)
    except Exception as exc:
        print(f"[event] {exc!r}", flush=True)


def check_credentials() -> int:
    import urllib.request

    if not APP_ID or not APP_SECRET:
        print("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET（可写在同目录 .env 里）")
        return 2
    payload = json.dumps({"app_id": APP_ID, "app_secret": APP_SECRET}).encode()
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=payload, headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:
        print(f"请求失败：{exc}")
        return 1
    if data.get("code") == 0:
        print("凭据有效，已获取 tenant_access_token（长度 %d）" % len(data.get("tenant_access_token", "")))
        return 0
    print(f"凭据无效：code={data.get('code')} msg={data.get('msg')}")
    return 1


def main() -> None:
    if "--check" in os.sys.argv:
        raise SystemExit(check_credentials())
    if not LARK_OK:
        raise SystemExit("缺少依赖：python3 -m pip install lark-oapi")
    if not APP_ID or not APP_SECRET:
        raise SystemExit("请设置 FEISHU_APP_ID / FEISHU_APP_SECRET（或写在同目录 .env 里）")

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(on_message).build())
    level = lark.LogLevel.DEBUG if os.environ.get("FSBOT_DEBUG") else lark.LogLevel.INFO
    ws = lark.ws.Client(APP_ID, APP_SECRET, event_handler=handler, log_level=level)
    print(f"w bot 工作台已启动（mock={MOCK}）", flush=True)
    ws.start()


if __name__ == "__main__":
    main()
