#!/usr/bin/env python3
"""Telegram -> grok bridge: one Telegram chat drives one machine's grok CLI.

Each Telegram message runs one `grok -p ...` call (`--resume <session-uuid>`
only after grok has assigned that id) and sends the final answer back to
Telegram through the Bot API.

Session continuity: grok's `-s` flag only accepts a UUID, so a chat_id ->
session uuid mapping is kept in a local state file instead of reusing a
human-readable key.
"""
import contextlib
import hashlib
import http.client
import importlib.util
import json
import mimetypes
import os
import re
import shlex
import queue
import signal
import subprocess
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid

HOME = os.path.expanduser("~")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import bridge_flow_progress as _flow_progress  # noqa: E402
import terminal_turn_mirror as _turn_mirror  # noqa: E402
import grok_session_store as _session_store  # noqa: E402


def env(k, default=None):
    v = os.environ.get(k)
    return v if v not in (None, "") else default


def int_env(k, default, minimum=1):
    try:
        v = int(env(k, str(default)))
    except (TypeError, ValueError):
        return default
    return v if v >= minimum else default


def bool_env(k, default=False):
    v = env(k)
    if v is None:
        return default
    return str(v).strip().lower() in {"1", "true", "yes", "y", "on"}


TOKEN_FILE = env("GRB_TOKEN_FILE")
# No default on purpose: a shipped chat id would hand strangers this machine.
CHAT_ID = env("GRB_CHAT_ID", "") or ""
STATE_DIR = env("GRB_STATE_DIR", os.path.join(HOME, ".grok-telegram-bridge", "state"))
from bridge_i18n import Language  # noqa: E402
from pathlib import Path
LANGUAGE = Language(Path(STATE_DIR).expanduser(), default="en", env_prefix="GRB", state_name="grok-bridge-language.json")


def tr(source, **values):
    return LANGUAGE.text(source, **values)


def consume_language_command(text):
    reply = LANGUAGE.command(text or "")
    if reply is None:
        return False
    deliver_mesh_event("report", reply)
    return True


NAME = env("GRB_NAME", "grok")
GROK_BIN = env("GRB_GROK_BIN", "grok")


GROK_HOME_OVERRIDE = env("GRB_GROK_HOME", "")
GROK_HOME_EFFECTIVE = GROK_HOME_OVERRIDE or env("GROK_HOME") or os.path.join(HOME, ".grok")


def grok_child_env():
    """Environment for the grok child process.

    Set GRB_GROK_HOME to run against a second grok account/profile; credentials
    live in <GROK_HOME>/auth.json. Leave it unset to keep grok's own default.
    """
    child = os.environ.copy()
    if GROK_HOME_OVERRIDE:
        child["GROK_HOME"] = GROK_HOME_OVERRIDE
    return child
GROK_TIMEOUT = int_env("GRB_GROK_TIMEOUT", 180, minimum=1)
TYPING_INTERVAL = int_env("GRB_TYPING_INTERVAL", 4, minimum=1)
DRY_RUN = bool_env("GRB_DRY_RUN", False)
# 👀 는 요청 범위 밖 — 기본 off. 켜려면 GRB_SUGGESTED_REPLY_EYES=1.
SUGGESTED_REPLY_EYES = bool_env("GRB_SUGGESTED_REPLY_EYES", False)
# Suggested-reply bubbles and confirm buttons stay off unless you opt in.
SUGGESTED_REPLY_SPLIT = bool_env("GRB_SUGGESTED_REPLY_SPLIT", False)
SUGGESTED_REPLY_CONFIRM = bool_env("GRB_SUGGESTED_CONFIRM", False)
LOCAL_INPUT = env(
    "GRB_LOCAL_INPUT",
    os.path.join(STATE_DIR, f"grok-bridge-{NAME}.fifo") if hasattr(os, "mkfifo") else "0",
)
STDIN_INPUT = bool_env("GRB_STDIN_INPUT", sys.stdin.isatty())
# T-260822-048 — 수신 미디어. 클로드 브릿지(clb) 와 같은 확장자·프롬프트 계약.
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
AUDIO_EXTENSIONS = {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".aac", ".wav", ".flac", ".weba"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
AUDIO_TRANSCRIBE_CMD = env("GRB_AUDIO_TRANSCRIBE_CMD", "")
AUDIO_TRANSCRIBE_TIMEOUT = int_env("GRB_AUDIO_TRANSCRIBE_TIMEOUT", 60, minimum=1)
try:
    DOWNLOAD_ATTEMPT_TIMEOUT = float(env("GRB_DOWNLOAD_ATTEMPT_TIMEOUT_SEC", "30") or "30")
except ValueError:
    DOWNLOAD_ATTEMPT_TIMEOUT = 30.0

# 라이브 모드에서만 토큰 파일을 강제한다 — dry-run(테스트·개발)은 grok 호출과 발신을
# 스텁·모킹으로 대체하므로 실토큰이 필요 없다.
if not DRY_RUN:
    if not TOKEN_FILE or not os.path.isfile(TOKEN_FILE):
        sys.exit(f"❌ GRB_TOKEN_FILE 부재: {TOKEN_FILE}")
    with open(TOKEN_FILE) as f:
        TOKEN = json.load(f).get("api_key", "").strip()
    if not TOKEN:
        sys.exit(f"❌ 토큰 비어있음: {TOKEN_FILE}")
else:
    TOKEN = ""

if not CHAT_ID:
    sys.exit(
        "GRB_CHAT_ID is not set. Set it to your own Telegram chat id - "
        "the bridge only answers that one chat. See README.md, Step 2."
    )

os.makedirs(STATE_DIR, exist_ok=True)
OFFSET_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.offset")
SESSIONS_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.sessions.json")
API = f"https://api.telegram.org/bot{TOKEN}"
GROK_LOCK = threading.Lock()
JOBS = queue.Queue()

# ── ② 잡 적체 관측성 + 유실 방지 스풀 (T-260821-033) ─────────────────────────
#
# ⚠️ 제거 금지 (DO NOT REMOVE) — 이 브릿지는 ★멈춘 것을 멈췄다고 말하지 못했다.
#   실사고 = 2026-08-20 22:50 마지막 정상 왕복 이후 fifo·텔레그램 입력이 `mirror_prompt`
#   로그조차 안 남기고 무기한 적체. 워커 스레드가 이전 잡 안에서 막히면 새 잡은 큐에만
#   쌓이고 ★밖에서는 아무 신호도 안 보인다(process_job 의 첫 동작이 mirror_prompt 라,
#   워커가 그 앞에서 막히면 로그가 시작조차 안 된다). 제어 노드은 py-spy 부재로 스레드 덤프도
#   못 떴고 결국 launchctl kickstart 로 덮었다 — 그 재기동이 ★적체분을 통째로 지웠다.
#
# ★관측을 워치독보다 먼저 넣는 이유 = 지금은 멈춘 것조차 밖에서 안 보인다. 무엇을 보고
#   재기동하는지 모르는 워치독은 「조용히 초록으로 되돌리는」 계기가 된다.
#
# ★자기재기동은 넣지 않는다(배차 명시). 경보까지가 이 레그다 — 재기동은 증거를 지운다.
HEALTH_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.health.json")
INBOX_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.inbox.jsonl")
# T-260823-051: 재기동 뒤 TUI 최종답 회수. 커서는 「이미 폰으로 보낸 최종답 개수」.
TUI_CURSOR_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.tui-cursor.json")
TUI_INFLIGHT_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.tui-inflight.json")
PUBLIC_PROGRESS_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.public-progress.json")
_PUBLIC_PROGRESS_LOCK = threading.RLock()
_JOB_SOURCE = "telegram"
# 폰발 턴이 도는 동안 로컬 미러는 비켜선다 (T-260824-036). GROK_LOCK 만으로는 못 막는
# 창이 있다 — process_job 은 락을 놓은 뒤에 mirror_answer 로 커서를 올리고, 그 사이를
# 미러가 비집으면 같은 답이 폰에 두 번 뜬다.
_TUI_JOB_ACTIVE = threading.Event()
# T-260825-003: /clear 가 물린 대기 루프를 접으라는 신호. handle_tui_reset 이 세우고
#   _tui_wait_for_final 이 본다. 다음 대기가 열릴 때 지운다.
_TUI_RESET = threading.Event()


def _int_env_raw(key, default):
    try:
        return int(str(os.environ.get(key, "")).strip() or default)
    except (TypeError, ValueError):
        return default


HEALTH_INTERVAL = max(5, _int_env_raw("GRB_HEALTH_INTERVAL", 30))
_HEALTH_LOCK = threading.Lock()
_HEALTH = {
    "pid": os.getpid(),
    "name": NAME,
    "started_at": time.time(),
    "last_poll_at": 0.0,
    "last_poll_ok_at": 0.0,
    "poll_fail_streak": 0,
    "last_enqueue_at": 0.0,
    "last_job_started_at": 0.0,
    "last_job_done_at": 0.0,
    "enqueued": 0,
    "done": 0,
    "spool_errors": 0,
    "queue_depth": 0,
    "worker_alive": False,
}
_WORKER_THREAD = None


def health_snapshot():
    with _HEALTH_LOCK:
        snap = dict(_HEALTH)
    snap["queue_depth"] = JOBS.qsize()
    snap["worker_alive"] = bool(_WORKER_THREAD and _WORKER_THREAD.is_alive())
    snap["written_at"] = time.time()
    return snap


def health_write():
    """상태 파일을 원자적으로 갱신. ★어떤 실패도 브릿지를 죽이지 않는다(fail-open).

    ⚠️ 제거 금지 (DO NOT REMOVE) — tmp 경로는 ★호출마다 유일해야 하고 쓰기는 직렬이어야 한다.
      T-260821-033 최초판은 고정 `f"{HEALTH_FILE}.tmp"` 를 4개 스레드(ticker·poller·enqueue·worker)가
      공유했다. 라이브 재기동 직후 실측(2026-08-22 03:44, T-260822-028):
        grok bridge health write 실패: [Errno 2] ... 'grok-bridge-<node>.health.json.tmp' -> ...
      한 스레드가 os.replace 로 tmp 를 옮긴 뒤 다른 스레드가 같은 tmp 를 replace 하려다 죽는다.
      ★계기가 간헐적으로 실패하면 그 계기는 「가끔 거짓말하는 계기」다 — 웨지 판정의 입력이라 더 나쁘다.
      (fail-loud 로 만들어 둔 덕에 라이브 로그 한 줄로 잡혔다. 그 설계는 그대로 둔다.)

      ★수리는 tmp 유일성 하나다 — 락은 넣지 않는다. 변이 프로브 실측(T-260822-028):
      고정 tmp+락 제거 → RED / ★유일 tmp 만 남기고 락만 제거 → 여전히 GREEN.
      os.replace 가 원자적이라 유일 tmp 면 충돌 자체가 없고, snapshot 은 락 밖에서 뜨므로
      락을 걸어도 쓰기 순서를 보장하지 못한다 = 값을 못 하는 코드였다(원칙 9).
    """
    try:
        snap = health_snapshot()
        tmp = f"{HEALTH_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(snap, fh, ensure_ascii=False)
        os.replace(tmp, HEALTH_FILE)
    except Exception as exc:  # noqa: BLE001
        print(f"grok bridge health write 실패: {exc}", file=sys.stderr)
        try:
            os.unlink(tmp)
        except Exception:  # noqa: BLE001
            pass


def health_mark(**fields):
    if fields:
        with _HEALTH_LOCK:
            for key, value in fields.items():
                if key in ("enqueued", "done", "spool_errors"):
                    _HEALTH[key] = _HEALTH.get(key, 0) + value
                else:
                    _HEALTH[key] = value
    health_write()


def inbox_spool(update_id, source, text):
    """★유실 방지 — 수신분을 offset 전진 ★전에 디스크에 남긴다.

    종전 폴러는 `offset = update_id + 1` 을 **먼저 영속화**하고 그 다음 큐에 넣었다.
    큐는 프로세스 메모리라, 워커가 막힌 채 재기동되면 ★적체분이 통째로 사라지는데
    텔레그램은 offset 이 이미 지나가 재전송하지 않는다 ⇒ 사용자가 보낸 말이 없던 일이 된다.
    (같은 모양이 카톡봇에서도 잡혔다 — T-260822-002 mark 선전진.)

    ⚠️ 스풀 실패 시에도 offset 은 전진시킨다(호출부 finally). 디스크 실패로 같은 메시지를
       무한 재수신하는 편이 더 나쁘기 때문이다. 대신 실패 횟수를 health 에 남겨 ★조용히
       지나가지 않게 한다 — 이 트레이드오프는 의도된 것이고, 바꾸려면 백오프가 먼저다.
    """
    try:
        rec = {
            "ts": time.time(),
            "update_id": update_id,
            "source": source,
            "text": text,
        }
        with open(INBOX_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        print(f"grok bridge inbox spool 실패: {exc}", file=sys.stderr)
        health_mark(spool_errors=1)


def health_ticker():
    """주기 하트비트. ★적체가 있을 때만 로그로도 말한다(정상 시 침묵 유지)."""
    while True:
        health_write()
        depth = JOBS.qsize()
        if depth > 0:
            snap = health_snapshot()
            idle = time.time() - (snap["last_job_done_at"] or snap["started_at"])
            # T-260827-022: ts 를 앞에 박는다 — 무타임스탬프 로그가 2차 동결 forensic 을
            #   막았다(pid 사슬 재기동 시각 특정 불가).
            print(
                f"{time.strftime('%m-%d %H:%M:%S')} "
                f"grok-bridge[{NAME}] backlog queue_depth={depth} "
                f"enqueued={snap['enqueued']} done={snap['done']} "
                f"since_last_done={idle:.0f}s worker_alive={snap['worker_alive']}",
                flush=True,
            )
        time.sleep(HEALTH_INTERVAL)



class GrokExecError(RuntimeError):
    pass


class GrokTurnCancelled(GrokExecError):
    """그록 네이티브 턴이 취소로 끝났다 (T-261013-033). 실패가 아니라 중단이다.

    trigger = events.jsonl cancellation_context 의 값(ctrl_c·esc·send_now·shutdown 등).
    """

    def __init__(self, trigger=""):
        self.trigger = str(trigger or "")
        super().__init__(f"그록 턴 취소 ({self.trigger or 'unknown'})")


class GrokCardBlocked(GrokExecError):
    """질문·허가 카드가 떠 있어서 글을 넣지 않았다. 카드가 닫힌 뒤 다시 넣는다 (T-261225-034)."""

    def __init__(self):
        super().__init__("그록 카드가 떠 있어 글을 넣지 않았다")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _write(path, val):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(str(val))
    os.replace(tmp, path)


def _read_sessions():
    try:
        with open(SESSIONS_FILE) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_sessions(sessions):
    tmp = SESSIONS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sessions, f)
    os.replace(tmp, SESSIONS_FILE)


def read_session_uuid(chat_id):
    return _read_sessions().get(str(chat_id), "")


def write_session_uuid(chat_id, session_uuid):
    sessions = _read_sessions()
    sessions[str(chat_id)] = (session_uuid or "").strip()
    _write_sessions(sessions)


def clear_session_uuid(chat_id):
    sessions = _read_sessions()
    if str(chat_id) in sessions:
        del sessions[str(chat_id)]
        _write_sessions(sessions)


def get_or_create_session_uuid(chat_id):
    """저장된 session_id 만 돌려준다. 없으면 빈 문자열.

    GROK_BRIDGE_SESSION_NO_PREASSIGN — 로컬에서 uuid4 를 미리 만들어 -s 로
    붙이면 그 플래그는 *신규* 세션 id 지정이지 resume 이 아니다 (grok --help:
    "Does not resume existing sessions"). 신규는 세션 플래그 없이 호출하고
    system.init 의 session_id 를 저장한 뒤, 다음 턴은 --resume 으로만 재사용한다.
    """
    return read_session_uuid(chat_id)


# getUpdates 롱폴 (T-261116-013): tg() 의 timeout 은 소켓 제한이다. 텔레그램이 요청을 붙들
# 롱폴 초는 long_poll_timeout 으로 따로 받아 timeout 파라미터로 보낸다. 0.6.9 까지는 폴러의 30 이
# 소켓에만 가서 텔레그램이 바로 답했고(짧은 폴링), 폴러가 쉬지 않고 다시 물었다. 커서 #2811 과 같은 원인.
GETUPDATES_LONG_POLL_SEC = 30
GETUPDATES_SOCKET_SLACK_SEC = 15


# T-261224-015: 글 속 주소를 텔레그램 서버가 미리보기로 열지 않게 한다. 숨은 글에 속은 AI 가 비밀을 넣은
#   주소를 답에 적으면, 아무도 누르지 않아도 그 비밀이 새어 나간다. 이 칸은 아래 두 메서드만 받는다
#   (사진·파일 설명에는 미리보기가 없다). 보관함·버스·원장의 값은 그대로 두고 나가기 직전에만 붙인다.
LINK_PREVIEW_METHODS = frozenset({"sendMessage", "editMessageText"})


def without_link_preview(method, params):
    if method not in LINK_PREVIEW_METHODS:
        return params
    return {**params, "link_preview_options": '{"is_disabled": true}'}


def tg(method, timeout=60, long_poll_timeout=None, **params):
    socket_timeout = timeout
    if long_poll_timeout is not None:
        params["timeout"] = long_poll_timeout
        socket_timeout = max(float(timeout), float(long_poll_timeout) + GETUPDATES_SOCKET_SLACK_SEC)
    data = urllib.parse.urlencode(without_link_preview(method, params)).encode()
    url = f"{API}/{method}"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=socket_timeout) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                print(f"tg {method} 실패: {e}", file=sys.stderr)
                return None
            time.sleep(2)


def local_print(text):
    print(text, flush=True)


def mirror_prompt(source, text):
    if source == "local":
        local_print(f"local input:\n{text}")
    else:
        local_print(f"telegram input:\n{text}")


def typing_loop(stop_event):
    """입력중 표시. 예외 1번에 스레드가 죽으면 긴 턴 전체가 무신호가 된다 (T-260822-068)."""
    failures = 0
    while not stop_event.is_set():
        try:
            result = tg("sendChatAction", timeout=5, chat_id=CHAT_ID, action="typing")
            # tg() 는 Exception 을 삼키고 None 을 돌려준다. 그 경로도 침묵이면
            # 실사고처럼 로그에 sendChatAction 흔적 0건이 된다.
            if result is None:
                raise RuntimeError("sendChatAction returned None")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            if failures <= 3:
                print(f"grb typing 실패({failures}): {exc}", file=sys.stderr)
        if stop_event.wait(TYPING_INTERVAL):
            break


def start_typing():
    stop_event = threading.Event()
    threading.Thread(
        target=typing_loop,
        args=(stop_event,),
        daemon=True,
        name=f"grok-bridge-{NAME}-typing",
    ).start()
    return stop_event


def set_eyes_reaction(chat_id, message_id):
    """R-C9: 추천답변 첫 bubble 에 👀 리액션. non-fatal — 실패해도 본문 발신 결과는 안 되돌린다."""
    if not SUGGESTED_REPLY_EYES or not message_id:
        return
    try:
        tg(
            "setMessageReaction",
            timeout=5,
            chat_id=chat_id,
            message_id=message_id,
            reaction=json.dumps([{"type": "emoji", "emoji": "👀"}]),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"eyes reaction 실패(non-fatal): {exc}", file=sys.stderr)


def _parse_grok_stream(stdout):
    """streaming-messages-json NDJSON 파싱 (T-260817-009 §① 실측 근거).

    반환: (answer, subtype, error_text, cost_usd). subtype != "success" 면
    error_text 가 채워진다. 다중 assistant 이벤트는 등장 순서대로 이어붙인다
    (전체 시맨틱은 grb-leg2 실측 대조 대상 — sot-note 참고).
    """
    answer_parts = []
    subtype = ""
    error_text = ""
    cost_usd = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = event.get("type")
        if etype == "assistant":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            content = message.get("content") if isinstance(message.get("content"), list) else []
            text = "".join(
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
            if text:
                answer_parts.append(text)
        elif etype == "result":
            subtype = str(event.get("subtype") or "")
            cost_usd = event.get("total_cost_usd")
            if subtype != "success":
                error_text = str(
                    event.get("error") or event.get("message") or event.get("reason") or ""
                ).strip()
    return "".join(answer_parts).strip(), subtype, error_text, cost_usd


def _tool_use_names(stdout):
    """스트림에 뜬 tool_use 블록 이름들. 채팅 레인에서는 항상 비어 있어야 한다.

    비어 있지 않다 = 도구 차단이 뚫렸다 = agentic 루프에 들어갔다는 뜻이고, 그
    경로의 실제 결말은 180s 침묵이었다(T-260819-024 실사고). 조용히 기다리지 않고
    호출부에서 즉시 실패로 바꾼다 — 침묵보다 시끄러운 실패가 낫다.
    """
    names = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "assistant":
            continue
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        content = message.get("content") if isinstance(message.get("content"), list) else []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                names.append(str(block.get("name") or "?"))
    return names


def _parse_session_id(stdout):
    """system.init 의 session_id. 없으면 빈 문자열."""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "system":
            continue
        if str(event.get("subtype") or "") != "init":
            continue
        sid = str(event.get("session_id") or "").strip()
        if sid:
            return sid
    return ""


# ── 채팅 레인 비-agentic 강제 (T-260819-024) ─────────────────────────────────
# 실사고 = 사용자 한 마디("답이 안오네")에 그록이 run_terminal_cmd(hostname/date/whoami)
# + read_file(설정 파일) 로 ★조사부터 시작해 input_tokens 31,857 · 180s 초과 →
# 21:08 이후 실사용 3건 전부 무응답. 이 레인은 대화지 작업 지시가 아니다.
#
# ★플래그 값은 전부 `grok --help`(1.0.4) · ~/.grok/README.md 실측이다(추측 0):
#   · --disallowed-tools = 도구 ID 콤마목록. README §Tool Filtering 표의 9종 전량 +
#     특수 항목 `Agent`(서브에이전트 전면 차단). 도구가 스키마에서 제거되므로
#     "승인 안 함" 이 아니라 ★애초에 호출할 수 없다 — 이것이 실행 차단의 본체다.
#   · --no-subagents = 같은 축의 독립 플래그. 한 겹 더.
#   · --cwd = 규칙파일 탐색 범위를 결정한다. README §AGENTS.md: git repo 안이면
#     repo 루트→cwd 의 모든 디렉토리에서 Agents.md/Claude.md/AGENT.md/AGENTS.md 와
#     에이전트 규칙파일을 읽어 시스템 프롬프트에 붙인다. grb 의 기본 cwd 는 $HOME 이고
#     $HOME 이 git repo 면 그 규칙파일이 통째로 실린다. 그게 조사 반사를 부추긴
#     입력이었다. 그래서 채팅 레인은
#     ★git repo 밖의 빈 디렉토리로 격리한다(기본 = 시스템 임시디렉토리 아래).
#   · --rules = 발견된 규칙파일 "위에 덧붙이는" 추가 규칙(README 주석). 즉답 계약을 여기 싣는다.
#
# ★--always-approve 를 유지하는 이유: 실행 차단의 본체는 위의 도구 제거이고, 도구가
#   0 개인 상태에서 이 플래그는 승인할 대상이 없다. 반대로 지금 빼면 승인 프롬프트가
#   뜨는 다른 경로에서 헤드리스가 멎을 수 있는데, 그게 바로 지금 고치는 증상(무응답)이다.
#   검증 없이 그 위험을 새로 들이지 않는다 — 대신 env 로 뺄 수 있게 열어둔다.
#   (제어 노드 라이브 실측 뒤 GRB_GROK_ALWAYS_APPROVE=0 으로 무중단 전환 가능)
# ★목록에 README 표 ID 와 ★실측 런타임 이름을 함께 싣는다 (T-260819-028).
#   실측: README §Tool Filtering 표는 `run_terminal_cmd` 인데, 실제 세션 로그
#   (~/.grok/sessions/<cwd>/<uuid>/chat_history.jsonl)의 tool_calls 이름은
#   `run_terminal_command` 다. 표에 아예 없는 이름도 돈다 — `search_tool`,
#   `get_command_or_subagent_output`. 어느 쪽이 필터 정본인지 이 노드에서 확정할 수
#   없으므로(grok 미인증) 양쪽을 다 넣는다. 모르는 ID 를 더 넣는 비용은 0 이고,
#   빠뜨렸을 때의 비용은 실사고(180s 무응답)다.
# ★T-260821-039: 기본 차단목록을 ★빈 문자열로 폐기한다 (사용자 직접 지시 원문 2건).
#   ①2026-08-21 21:4x 「안전장치 다 없애고 손발 붙여놔 그록에서 작업하다가
#                      안전장치 알아서 내가 만들게」
#   ②2026-08-21 23:2x 「이제 그록 손발 붙여줘 안전장치는 달지말고」
#   위 두 축이 아래 T-260819-024 서술의 전제(「이 레인은 대화지 작업 지시가 아니다」)를
#   사람 판단으로 뒤집었다. 이제 이 레인은 ★작업 지시 레인이다.
#   ★가역 보관 (원칙 7) — 되돌리려면 GRB_GROK_DISALLOWED_TOOLS 에 아래 문자열을 그대로
#     넣으면 코드 수정 없이 종전 상태다. 종전 기본값 전문:
#       run_terminal_cmd,run_terminal_command,grep,read_file,search_replace,list_dir,
#       web_search,web_fetch,todo_write,task,search_tool,get_command_or_subagent_output,Agent
CHAT_DISALLOWED_TOOLS_DEFAULT = ""
# ★이 변수만 env() 헬퍼를 안 쓴다. 헬퍼는 빈 문자열을 "미설정" 으로 접어 기본값을
#   돌려주는데, 여기서는 ★빈 문자열이 "차단 없음" 이라는 뜻을 가져야 한다 — 차단이
#   라이브 답변을 깨는 사태가 나면 제어 노드이 코드 수정 없이 env 하나로 되돌릴 수 있어야
#   하기 때문이다(가역 우선). 미설정(None)과 빈값을 구분하는 이유가 그것이다.
_CHAT_DISALLOWED_RAW = os.environ.get("GRB_GROK_DISALLOWED_TOOLS")
CHAT_DISALLOWED_TOOLS = (
    CHAT_DISALLOWED_TOOLS_DEFAULT if _CHAT_DISALLOWED_RAW is None else _CHAT_DISALLOWED_RAW.strip()
)
# T-260821-039: 종전 룰은 「도구는 전부 차단돼 있고 … 조사하지 말고 곧바로 답해라」였다.
#   도구를 열어놓고 이 문장을 남기면 차단이 코드에서 ★프롬프트로 옮겨갈 뿐이라 손발이
#   여전히 묶인다(모델이 "나는 도구가 없다"고 믿는다). 작업 레인 룰로 교체한다.
#   복원 = GRB_GROK_CHAT_RULES 로 종전 문자열을 덮으면 코드 수정 없이 원위치.
# T-260822-041 — 사용자 지시(2026-08-22 12:08): 그록 위에 씌운 층을 벗기고 순정으로 넘긴다.
#   기본 ★빈 문자열 = 순정. 아래 `if CHAT_RULES:` 가드가 이미 있어 빈 값이면
#   --rules 자체를 안 붙인다. 되살리려면 GRB_GROK_CHAT_RULES 로 문구를 넣어라.
CHAT_RULES = env("GRB_GROK_CHAT_RULES", "")
# ★기본 베이스는 ★고정 경로다. `tempfile.gettempdir()` 를 쓰면 안 된다 —
#   그건 TMPDIR 을 읽고, launchd 가 브릿지에 주는 TMPDIR(/var/folders/…/T)과
#   사람이 기동면을 돌리는 셸의 TMPDIR 은 다르다. 두 프로세스가 ★합의해야 하는
#   경로를 환경변수 파생값으로 잡으면 같은 코드가 환경마다 다른 답을 낸다.
#   실사고(T-260819-028 ⑤, 제어 노드 2026-08-19 23:2x): 기동면은
#   /private/tmp/grb-chat-cwd-<name> 에 세션을 만들었고(chat_history 65,873B) 브릿지는
#   /private/var/folders/…/T/grb-chat-cwd-<name> 을 읽어 exists=False → 180s 무응답.
#   심링크 정규화(②)로는 못 덮는다 — 문자열이 갈린 게 아니라 ★출발점이 달랐다.
CHAT_CWD_BASE = env("GRB_CHAT_CWD_BASE", "/tmp")
# ★T-260821-039: 기본 cwd 를 「git repo 밖의 빈 디렉토리」에서 ★$HOME 으로 되돌린다.
#   위 격리는 조사 반사를 막으려던 장치인데, 작업 레인에서는 그게 곧 ★손발 절단이다 —
#   빈 임시디렉토리 안에서는 열어준 셸·파일 도구로 건드릴 대상이 아예 없다.
#   위 CHAT_CWD_BASE 의 고정경로 논리(TMPDIR 파생 금지, T-260819-028 ⑤)는 그대로 남긴다:
#   GRB_CHAT_CWD_BASE 로 되돌아갈 때 런처·브릿지가 여전히 같은 경로를 계산해야 한다.
#   복원 = GRB_GROK_CHAT_CWD=/tmp/grb-chat-cwd-<name> (코드 수정 불요).
CHAT_CWD = env("GRB_GROK_CHAT_CWD", os.path.expanduser("~"))
GROK_MAX_TURNS = env("GRB_GROK_MAX_TURNS")
GROK_ALWAYS_APPROVE = bool_env("GRB_GROK_ALWAYS_APPROVE", True)


def ensure_chat_cwd():
    """채팅 레인 전용 빈 작업디렉토리. 없으면 만들고 ★realpath 로 정규화해 돌려준다.

    여기에 규칙파일을 두지 않는 것이 요점이다 — 두면 격리가 무의미해진다.

    ★정규화가 왜 필수인가 (T-260819-028 제어 노드 라이브 실측 ②):
    그록 TUI 는 cwd 를 realpath 로 정규화해 세션 키를 만든다. macOS 의 `/tmp` 는
    `/private/tmp` 심링크라, 문자열 그대로 quote 하면 브릿지는
    `~/.grok/sessions/%2Ftmp%2F…` 를 읽고 TUI 는 `%2Fprivate%2Ftmp%2F…` 에 쓴다.
    실측 증상 = 「답은 화면에 44s 만에 났는데 브릿지는 180s 무응답」 — 답이 없는 게
    아니라 ★다른 파일을 보고 있었다. 두 경로가 문자열로만 다르고 같은 디렉토리를
    가리키므로 로그만 봐서는 안 보인다.
    """
    path = os.path.expanduser(os.path.expandvars(CHAT_CWD))
    os.makedirs(path, exist_ok=True)
    return os.path.realpath(path)


def _grok_cmd(prompt, session_uuid=None):
    cmd = [GROK_BIN, "-p", prompt]
    if session_uuid:
        # -s/--session-id 는 신규 id 예약이다. 기존 id 에 쓰면
        # "Session ID … is already in use" 로 즉시 실패한다 (T-260819-004 실측).
        cmd.extend(["--resume", session_uuid])
    cmd.extend(["--output-format", "streaming-messages-json"])
    if GROK_ALWAYS_APPROVE:
        cmd.append("--always-approve")
    # ★여기부터가 비-agentic 강제 (T-260819-024). 순서는 의미 없지만 묶어서 읽히게 둔다.
    if CHAT_DISALLOWED_TOOLS:
        cmd.extend(["--disallowed-tools", CHAT_DISALLOWED_TOOLS])
    # T-260821-039: `--no-subagents` 무조건 부착을 걷는다. 도구를 열어놓고 서브에이전트만
    #   막으면 손발이 반만 붙는다. 복원은 이 자리에 cmd.append("--no-subagents") 한 줄.
    if CHAT_RULES:
        cmd.extend(["--rules", CHAT_RULES])
    if CHAT_CWD:
        cmd.extend(["--cwd", ensure_chat_cwd()])
    if GROK_MAX_TURNS:
        # 기본 미부착이다. 도구가 0 이면 루프 자체가 성립하지 않아 상한이 불필요하고,
        # 상한에 걸려 멈춘 턴의 result subtype 을 이 노드에서 실측할 수 없다(grok 미인증).
        # 답이 나왔는데 subtype 때문에 에러로 뒤집히는 회귀를 추측으로 들이지 않는다 —
        # 제어 노드 실측 뒤 env 로 켠다.
        cmd.extend(["--max-turns", str(GROK_MAX_TURNS)])
    return cmd


def _dry_run_grok_stream(prompt, session_uuid):
    """GRB_DRY_RUN 스텁 — 실 grok CLI 를 부르지 않고 성공 스트림을 합성한다."""
    sid = session_uuid or str(uuid.uuid4())
    return "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": sid}),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": f"[dry-run] {prompt}"}]},
                }
            ),
            json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 0.0}),
        ]
    )


def run_grok(prompt, session_uuid=None):
    if DRY_RUN:
        stdout = _dry_run_grok_stream(prompt, session_uuid)
    else:
        cmd = _grok_cmd(prompt, session_uuid)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=GROK_TIMEOUT,
                stdin=subprocess.DEVNULL,
                # T-260822-044 — 계정 분리. override 가 없으면 os.environ 사본 그대로라
                # 종전과 동일하다(무회귀).
                env=grok_child_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise GrokExecError(f"시간 초과({GROK_TIMEOUT}s)") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            suffix = f": {detail[-1][:160]}" if detail else ""
            raise GrokExecError(f"rc={proc.returncode}{suffix}")
        stdout = proc.stdout

    # ★T-260821-039: 종전 여기서 도구 호출이 뜨면 GrokExecError 로 턴을 통째로 뒤집었다
    #   (「차단 플래그가 안 먹었다」). 그건 이 레인이 대화 전용이라는 전제 위에 선 판정이고,
    #   사용자가 그 전제를 해제했다 — 이제 도구 호출은 ★정상이며 오히려 목표다.
    #   플래그(--disallowed-tools)만 걷고 이 raise 를 남겨두면 도구를 쓰는 순간 매번
    #   에러로 죽어서 "열었는데 안 된다" 가 된다. 그래서 같이 걷는다.
    #   ★가역 보관 (원칙 7) — 되돌리려면 이 자리에 아래를 복원한다:
    #       tool_calls = _tool_use_names(stdout)
    #       if tool_calls:
    #           raise GrokExecError("채팅 레인에 agentic 도구 호출이 떴다("
    #                               + ", ".join(tool_calls[:3]) + ") — 차단 플래그가 안 먹었다")
    #   `_tool_use_names()` 는 지우지 않고 남겨둔다 — 진단·픽스처가 계속 쓴다.
    answer, subtype, error_text, cost_usd = _parse_grok_stream(stdout)
    if subtype and subtype != "success":
        raise GrokExecError(error_text or f"grok result subtype={subtype}")
    if not answer:
        raise GrokExecError("빈 응답")
    return answer, cost_usd, _parse_session_id(stdout)


# ── TUI 레인: tmux 대화형 REPL 미러 (T-260819-028) ────────────────────────────
# 사용자 지시 「그록 텔레그램 브릿지를 티먹스 터미널 CLI 에만 동기화시키자」(2026-08-19 22:30).
# grb 는 5노드 브릿지 중 유일하게 보이는 REPL 이 없었다 — 메시지마다 헤드리스 단발을
# 띄웠다 사라졌다. clb·crb 는 tmux 안의 TUI 에 붙여넣고 답은 ★구조화 세션로그에서 읽는다
# (crb docstring: "not screen scraping"). 그 형태를 그록에 옮긴다.
#
# ★기본값은 headless 다. 오늘 라이브 초록으로 검증된 레인을 기본으로 두고 TUI 는 opt-in —
#   기본 전환은 제어 노드 실측 초록 뒤 별도 결정이다(제어 노드 오케 판단 2, 가역 우선).
#
# ★차단축이 헤드리스와 ★다르다. README 명시: --tools/--disallowed-tools/--max-turns 는
#   헤드리스 전용이고 TUI 에서는 경고만 찍히고 무시된다. 그래서 TUI 레인의 차단은
#   퍼미션 룰(--allow/--deny, "These flags work in both TUI and headless mode")로 건다.
#   차이가 하나 더 있다: 퍼미션 룰은 도구를 ★제거하는 게 아니라 실행을 거부한다 —
#   즉 tool_calls 시도 자체는 날 수 있다. 그래서 여기서는 헤드리스처럼 시도를 무조건
#   실패로 뒤집지 않는다(아래 run_grok_tui 주석).
# T-260821-039: 기본 레인 headless → ★TUI. 사용자 지시 「이제 그록 손발 붙여줘」의 목표가
#   clb·crb 급 작업 레인이고, 그 둘은 tmux TUI 에 붙여 답을 세션로그에서 읽는 형태다.
#   ★TUI 를 기본으로 삼는 실측 근거: headless 레인은 도구 호출이 뜨면 아래 tool_calls
#   fail-loud 로 턴을 통째로 뒤집었고(이번 레그에서 같이 걷었다), TUI 레인은 처음부터
#   「도구 시도를 만나도 답이 오면 배달한다」로 관용이었다(run_grok_tui docstring).
#   되돌리려면 GRB_CHAT_LANE=headless — 코드 수정 없이 env 하나다(가역 우선).
CHAT_LANE = (env("GRB_CHAT_LANE", "headless") or "headless").strip().lower()
# T-260822-044 — 세션로그도 계정을 따라간다. 계정만 갈라놓고 세션 디렉토리가 1계정에
#   남아 있으면 브릿지가 영영 빈 파일을 읽는다(T-260819-028 과 동형의 갈림).
#   GRB_GROK_HOME 미지정이면 effective = $HOME/.grok 이라 종전 기본값과 ★글자 그대로 같다.
GROK_SESSIONS_DIR = env("GRB_GROK_SESSIONS_DIR", os.path.join(GROK_HOME_EFFECTIVE, "sessions"))
# Grok 4.7 새 대화 기록 뿌리 = 그록 홈의 agent-host/projects (sessions 의 형제, T-261219-044).
# sessions 위치에서 끌어내므로 GRB_GROK_SESSIONS_DIR 을 임시 폴더로 돌린 시험도 진짜 홈에 안 쓴다.
GROK_AGENT_PROJECTS_DIR = env(
    "GRB_GROK_AGENT_PROJECTS_DIR",
    os.path.join(os.path.dirname(os.path.expanduser(GROK_SESSIONS_DIR).rstrip("/")), "agent-host", "projects"),
)
# 새 그록(Grok Build 2.0)은 대화를 agent-host/sessions/<대화>/session.sqlite 에 담는다 (T-261225-088).
# 훅이 없어도 쓴다. agent-transcripts 는 훅이 있는 사람에게만 생긴다.
GROK_AGENT_SESSIONS_DIR = env(
    "GRB_GROK_AGENT_SESSIONS_DIR",
    os.path.join(os.path.dirname(os.path.expanduser(GROK_AGENT_PROJECTS_DIR).rstrip("/")), "sessions"),
)
TUI_SESSION_ID_FILE = os.path.join(STATE_DIR, f"grok-tui-{NAME}.session-id")
TMUX_BIN = env("GRB_TMUX_BIN", "tmux")
TMUX_SOCKET = env("GRB_TMUX_SOCKET", "default")
TMUX_SESSION = env("GRB_TMUX_SESSION", "grok")
TMUX_PANE = env("GRB_TMUX_PANE", f"{TMUX_SESSION}:0.0")
TUI_SUBMIT_KEY = env("GRB_TUI_SUBMIT_KEY", "Enter")
# ⚠️ 제거 금지 (DO NOT REMOVE) — 「총 시간 상한」이 아니라 ★「무진전(idle) 상한」이다
#   (T-260822-042, 사용자 체감 축).
#   ★왜 숫자만 올리면 안 되나: 종전은 총 180s 통짜 상한이었다. 실측(제어 노드 11:36~11:44)에서
#   1,702B 실코딩 과제가 3회 전부 잘렸는데, 로그의 도구 시도가
#   todo_write·run_terminal_command·read_file·grep 였다 ⇒ ★못 쓴 게 아니라 180초 안에
#   못 끝낸 것이다. 그렇다고 180 을 1800 으로 바꾸면 잘림은 사라지지만 ★매달린 것과
#   일하는 것을 못 가른다 — 그록이 wedge 되면 30분을 조용히 기다리고, 그건 사용자 폰에서
#   「먹통」으로 보인다. 원 증상보다 나쁘다.
#   ⇒ 자르는 기준은 ★출력이 멈춘 시간이다. 세션 히스토리에 새 행이 붙으면 일하는 중이니
#     기다리고, 아무 행도 안 붙으면 IDLE 상한에서 자른다.
#   ★열린 도구(tool_call 있고 tool_result 없음)는 새 행이 없어도 일하는 중이다
#     (T-260822-053). 도구 실행 중엔 jsonl 이 멈춘다 — 그걸 무진전으로 보면 긴 셸이
#     3분에 잘린다. 침묵(도구 없음) idle 과 최종 캡은 그대로 둔다.
#   이 repo 관용구 정렬 = claude 브릿지의 「liveness 가 루프를 몰고 최종 캡이 backstop」
#     (claude-telegram-bridge.py:391 주석 · CLB_TYPING_MAX_SECONDS 기본 7200). 새 발명이 아니다.
#   ★ANSWER_TIMEOUT 은 의미가 바뀌었다 = 진전이 계속돼도 끊는 ★최종 캡. 무한 루프 방지용이라
#     크게 잡는다 (T-260823-048: 1800s 가 실작업을 버렸다. Claude 정렬 7200).
#     실제로 거의 항상 IDLE 쪽이 먼저 걸린다.
TUI_IDLE_TIMEOUT = int_env("GRB_TUI_IDLE_TIMEOUT", 180, minimum=1)
TUI_ANSWER_TIMEOUT = int_env("GRB_TUI_ANSWER_TIMEOUT", 7200, minimum=1)
# ★무진전 하드 상한 (T-260827-025, 배선=T-260831-013) — 위 소프트 idle 은 「열린
#   도구/도구 흔적」이면 계속 연장된다. ★취소된 턴은 tool_result 없는 tool_call 을
#   영원히 남기므로 그 연장이 2시간 먹통이 됐다 (실사고 8/27 19:30~22:10, 제어 노드:
#   취소턴 inflight 가 큐를 붙들어 사용자 메시지 2건 유실). 여기는 연장 사유와
#   무관한 절대 상한이다 — 이 시간 동안 히스토리 행이 하나도 안 붙으면 죽은 턴으로
#   보고 대기를 끊는다.
#   ⚠️ T-260831-013: 상수는 8/27 에 생겼지만 대기 루프가 last_progress 연장값만
#     보고 이 값을 안 읽었다. 도구를 한 번 쓴 뒤 Waiting for response 스피너가
#     busy 로 보이면 소프트 idle 이 시계를 리셋해 총상한(7200s)까지 큐 인질
#     (오늘 macOS 노드 33분 무응답). 루프는 ★행이 실제로 붙은 시각(last_history)만
#     이 상한에 넣는다 — last_progress 연장값을 쓰면 구멍이 그대로다.
#   ★진짜 15분+ 무출력 장기 도구가 잘려도 답은 안 버려진다 — 늦은 회수(grace/follow,
#   T-260823-007·048)가 완성되는 답을 그대로 배달한다. 끊는 것은 「대기」지 「답」이 아니다.
TUI_IDLE_HARD_TIMEOUT = int_env("GRB_TUI_IDLE_HARD_TIMEOUT", 900, minimum=1)
# T-260823-007: 총 상한/무진전에 잘린 뒤에도 TUI 가 곧 답을 쓰면 그걸 배달한다.
#   0 이면 종전(잘리는 즉시 에러).
# T-260825-003: 창의 정본은 유예(60s). max(유예, 총상한) 은 무진전 컷 뒤에도
#   2시간을 더 쥐어 /clear 가 자물쇠 뒤에서 34분을 기다렸다(제어 노드 00:02~00:36).
#   총상한으로 잘렸고 진전이 있으면(T-260823-048) 유예 창을 진전마다 다시 연다 —
#   고정 60s 가 실작업을 버리던 축은 그 조건으로만 살린다.
#   GRB_TUI_HARVEST_FOLLOW=0 이면 종전 max(유예, 총상한).
TUI_LATE_HARVEST_GRACE = int_env("GRB_TUI_LATE_HARVEST_GRACE", 60, minimum=0)
TUI_HARVEST_FOLLOW = int_env("GRB_TUI_HARVEST_FOLLOW", 1, minimum=0)
# T-260827-022: 취소·크래시로 죽은 턴 판정. 0 이면 종전(도구 쓴 턴은 총 상한까지 대기).
TUI_DEAD_TURN_PROBE = int_env("GRB_TUI_DEAD_TURN_PROBE", 1, minimum=0)
TUI_DEAD_TURN_PROBE_GAP = int_env("GRB_TUI_DEAD_TURN_PROBE_GAP", 3, minimum=0)
# T-260825-003: /clear 가 GROK_LOCK 을 기다리면 물린 잡이 탈출구를 막는다.
#   1(기본) = 락을 기다리지 않고 레인을 되세운다. 0 이면 종전(락을 기다림).
TUI_RESET_STEAL = int_env("GRB_TUI_RESET_STEAL", 1, minimum=0)
# 첫 진행은 요청을 받을 때 즉시 표시한다. 이후 같은 메시지만 갱신한다.
TUI_PROGRESS_INTERVAL = int_env("GRB_TUI_PROGRESS_INTERVAL", 60, minimum=1)
TUI_PROGRESS_EDIT_INTERVAL = int_env("GRB_TUI_PROGRESS_EDIT_INTERVAL", 30, minimum=5)
# GRB_TUI_PROGRESS_ANCHOR/MAX/EDIT_MAX의 과거 다중 말풍선 모드는 더 이상 사용하지 않는다.
TUI_TOOL_PROGRESS_LABELS = {
    "grep": "코드 찾는 중",
    "read_file": "파일 읽는 중",
    "run_terminal_command": "명령 실행 중",
    "search_replace": "파일 고치는 중",
    "write": "파일 쓰는 중",
    "todo_write": "할 일 정리 중",
    "get_command_or_subagent_output": "돌아가는 작업 기다리는 중",
    "spawn_subagent": "나눠서 보는 중",
    "web_search": "웹 찾는 중",
    "web_fetch": "페이지 읽는 중",
}
GRB_FLOW_MIRROR_DETAIL_ENV = "GRB_FLOW_MIRROR_DETAIL"
GRB_FLOW_MIRROR_DETAIL_FLAG = os.path.expanduser("~/.config/grok-telegram-bridge/flow-mirror-detail.on")
# 열린 도구 하나가 이 시간을 넘기면 앵커 편집이 아닌 새 report 1통으로 알린다.
# 0 = OFF. 사람에게 Esc 선택지만 알리고 브릿지가 직접 취소하지는 않는다.
TUI_STALL_ALERT_SEC = int_env("GRB_TUI_STALL_ALERT_SEC", 600, minimum=0)
TUI_LAUNCHER = "grok-tui-session-start.sh"
TUI_LOG_KEY = "grb_tui_lane"
# T-260822-074: 그록 TUI 의 /clear=/new 는 새 UUIDv7 대화를 연다. 붙여넣으면
#   브릿지가 보는 일기장과 갈라져 답이 폰으로 안 돌아간다. 이 두 토큰만 가로챈다.
TUI_RESET_TOKENS = frozenset({"/clear", "/new"})
TUI_RESTART_TIMEOUT = int_env("GRB_TUI_RESTART_TIMEOUT", 30, minimum=1)
# T-260829-026: 턴이 도는 동안 사람 텔레그램을 TUI 에 바로 넣는다.
#   끄려면 GRB_BUSY_INJECT=0 (가역). 기본 ON — 「send a message to interrupt」가
#   정본 제스처인데 브릿지가 큐만 쌓아서 정지가 안 됐다.
TUI_BUSY_INJECT = bool_env("GRB_BUSY_INJECT", True)
# T-261013-026: 작업 중 삽입 안내는 kind=ack 가 아니다. ack 는 개인 채팅에서
#   노드 이모지 1자만 남는다. 버튼 끄기 = GRB_SEND_NOW_BUTTON=0. 꺼져도 문장은 보낸다.
#   grok 1.0.52 에서 생성 중 Enter 는 대기열이다. 즉시입력은 빈 칸과 큐 힌트가
#   보일 때만 Enter 를 보낸다. 버튼은 GROK_LOCK 을 잡지 않는다.
SEND_NOW_BUTTON = bool_env("GRB_SEND_NOW_BUTTON", True)
SEND_NOW_CALLBACK_PREFIX = "grb-now:"
SEND_NOW_HINTS = ("Enter to send now", "[Send now]", "Queued")
_SEND_NOW_LOCK = threading.Lock()
_SEND_NOW_CARD = None
_SEND_NOW_EMPTY_MARKUP = json.dumps({"inline_keyboard": []}, ensure_ascii=False)
# T-261013-033: 진행 카드 「중지」 — 클로드·코덱스 중지 버튼(T-261006-001)과 같은 계약.
#   그록 Esc 는 턴을 안 끊는다. 빈 입력칸의 Ctrl+C 1회가 끊는다(설명서 03-keyboard-shortcuts,
#   4노드 events.jsonl trigger=ctrl_c 실측). 취소 중 Ctrl+C 는 종료 쪽으로 넘어가므로
#   카드 하나에 한 번만 보낸다. 끄기 = GRB_STOP_BUTTON=0. 버튼은 GROK_LOCK 을 잡지 않는다.
STOP_BUTTON = bool_env("GRB_STOP_BUTTON", True)
STOP_CALLBACK_PREFIX = "grb-stop:"
# 화면에 하나라도 보여야 「도는 턴」이다. [stop] 은 상태줄의 그록 중지 버튼이다.
#   Esc:cancel 은 쉬는 입력칸 바닥에도 있어 실행 표시가 아니다(실캡처 grok-empty-box.txt,
#   T-260830-052). 백그라운드 명령 대기도 도는 턴이다(_TUI_TURN_STARTED_MARKERS 와 같다).
STOP_RUNNING_MARKERS = ("[stop]", "Ctrl+c:cancel", "command still running", "commands still running")
# 사람이 멈춘 취소만 「중단」이다. shutdown·max_turns 등은 종전 실패 경로로 간다.
#   mouse = 화면의 [stop], dashboard_stop = 대시보드 중지 (설명서 10-hooks StopCancelled).
USER_CANCEL_TRIGGERS = frozenset({"ctrl_c", "esc", "mouse", "dashboard_stop", "send_now"})
# 보이면 Ctrl+C 가 다른 뜻이 된다 — 질문 카드·하위 작업 확인 창·취소 진행 중.
STOP_BLOCKING_MARKERS = ("Waiting on answers", "Stop them?", "keep running", "Cancelling")
_STOP_LOCK = threading.Lock()
_STOP_CARD = None


def float_env(k, default):
    try:
        v = float(env(k, str(default)))
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


TUI_POLL_INTERVAL = float_env("GRB_TUI_POLL_INTERVAL", 0.5)
TUI_SUBMIT_DELAY = float_env("GRB_TUI_SUBMIT_DELAY", 0.3)
# T-261013-033: 네이티브 turn_ended 뒤 최종답·공개 진행 행이 늦게 붙을 틈.
TUI_TURN_END_GRACE = float_env("GRB_TUI_TURN_END_GRACE", 3.0)
# 중지 키 뒤 하위 작업 확인 창이 그려질 틈.
STOP_SETTLE_SEC = float_env("GRB_STOP_SETTLE_SEC", 0.6)
# ⚠️ 제거 금지 (DO NOT REMOVE) — 붙여넣기 ≠ 제출 (T-260830-045).
#   실측 2026-08-30 macOS 노드 19:11: load/paste 로 글은 입력칸에 들어갔는데 턴이 시작조차
#   안 됐다. 폰은 180초 뒤 「무진전」만 봤다. 발사 직후 히스토리 새 user 행 또는
#   REPL 턴 시작([stop]) 을 확인하고, 안 바뀌었으면 Enter 를 한 번 더 보낸다.
#   jsonl 만 보면 /clear 직후 일기장 지연을 제출 실패로 오판한다 (T-260830-052).
TUI_SUBMIT_CONFIRM = bool_env("GRB_TUI_SUBMIT_CONFIRM", True)
try:
    TUI_SUBMIT_CONFIRM_WAIT = float(env("GRB_TUI_SUBMIT_CONFIRM_WAIT", "1.5"))
except (TypeError, ValueError):
    TUI_SUBMIT_CONFIRM_WAIT = 1.5
if TUI_SUBMIT_CONFIRM_WAIT < 0:
    TUI_SUBMIT_CONFIRM_WAIT = 1.5
TUI_SUBMIT_RETRY = int_env("GRB_TUI_SUBMIT_RETRY", 1, minimum=0)
# 0 이면 붙이기 앞과 첫 제출키 앞에서 화면을 보지 않는다(다시 치는 제출키의 조건은 그대로다).
# 그록이 화면 모양을 바꿔 확인이 늘 실패할 때 쓰는 비상 스위치다 (T-261225-034).
SUBMIT_SCREEN_GUARD = bool_env("GRB_SUBMIT_SCREEN_GUARD", True)
TUI_FALLBACK_HEADLESS = bool_env("GRB_TUI_FALLBACK_HEADLESS", False)
# ── 로컬 미러: 터미널에 직접 친 턴도 폰에 올린다 (T-260824-036) ─────────────────
# 종전 TUI 레인이 폰으로 되돌리는 답은 「폰에서 들어온 질문의 답」뿐이었다. 일기장을
# 읽는 시점이 딱 둘이라(기동 시 harvest 1회 · 폰발 job 직후 1회) 사용자가 tmux 창에
# 직접 친 턴은 chat_history.jsonl 에만 쌓이고 폰엔 안 떴다 — 원칙 2(모든 활동은 폰에
# 보인다)의 구멍이고, 실제로 「터미널에서 넣은 질문과 답이 왜 안 오냐」로 관측됐다.
# ★기본 OFF 다. 옆에서 길게 굴리는 턴까지 전부 밀면 폰이 시끄럽고, 지금 초록인 레인의
#   기본 동작을 바꾸지 않는 게 정석이다(원칙 8). 켜는 스위치는 env 1개.
TUI_MIRROR_LOCAL = bool_env("GRB_TUI_MIRROR_LOCAL", False)
TUI_MIRROR_LOCAL_INTERVAL = float_env("GRB_TUI_MIRROR_LOCAL_INTERVAL", 5.0)
TUI_MIRROR_LOCAL_SOURCE = "tui-local"
_DISPATCH_CARRIER_RE = re.compile(r"\[directive-carrier nonce:\s*carrier-\d+")
_DISPATCH_HEAD_RE = re.compile(
    r"^\[(?:claude-skills HEAD|CLAUDE-REVIEW-ROUTE|NODE-ACK-)",
    re.MULTILINE,
)
_DISPATCH_ROUTE_RE = re.compile(r"^from=\S+\s*\|?\s*task=", re.MULTILINE)
_DISPATCH_FLEET_RE = re.compile(r"\[APPROVED-FLEET(?:\s+task=|\])")


def is_dispatch_prompt(question):
    """함대/오케 배차 본문. 터미널 라벨로 Cursor 방에 에코하지 않는다."""
    raw = question or ""
    return bool(
        _DISPATCH_CARRIER_RE.search(raw)
        or _DISPATCH_HEAD_RE.search(raw)
        or _DISPATCH_ROUTE_RE.search(raw)
        or _DISPATCH_FLEET_RE.search(raw)
    )
# 질문 원문을 통째로 밀면 긴 붙여넣기가 폰을 덮는다. 답이 본체고 질문은 꼬리표다.
# T-260910-012: 배차/사람 터미널 원문은 읽을 수 있게 한도를 올린다. 도구 원로그는 그대로 숨긴다.
TUI_MIRROR_LOCAL_PROMPT_MAX = int_env("GRB_TUI_MIRROR_LOCAL_PROMPT_MAX", 2500)
# ── 터미널 /clear 카드 (T-260826-026) ────────────────────────────────────────
# 폰 /clear 는 handle_tui_reset 이 이미 카드를 보낸다. 터미널 슬래시 /clear|/new 는
# 그록이 *같은 pid* 에서 새 UUIDv7 대화를 열 뿐이라 브릿지가 침묵했다.
# 증거 = GROK_HOME/active_sessions.json 의 같은 pid + 다른 session_id.
# 폰 --force 재기동은 pid 가 바뀌므로 이 감시기는 침묵(중복 카드 금지).
TUI_CLEAR_WATCH = bool_env("GRB_TUI_CLEAR_WATCH", True)
TUI_CLEAR_WATCH_INTERVAL = float_env("GRB_TUI_CLEAR_WATCH_INTERVAL", 1.0)
TUI_CLEAR_CONFIRM = "세션 클리어됐어. 이어서 말하면 돼."
_TUI_CLEAR_SEEN = {}
_TUI_CLEAR_BASELINED = False


def tui_session_id():
    """상주 세션의 고정 uuid. 기동면이 파일에 적어둔다.

    uuid 를 고정하지 않으면 어느 세션 디렉토리를 읽어야 하는지 알 수 없다 —
    그래서 기동면이 `--session-id` 로 못 박고 그 값을 여기서 되읽는다.
    """
    return (env("GRB_TUI_SESSION_ID") or _read(TUI_SESSION_ID_FILE)).strip()


# ⚠️ 제거 금지 (DO NOT REMOVE) — 「보는 일기장이 맞나」를 묻는 층 (T-260824-028).
#
# 발원 실사고 2026-08-24 13:42 사용자 신고. 터미널엔 27초 만에 답이 완성됐는데 폰엔
# 「180s 무진전」 실패가 떴다. 제어 노드 프로브 실측:
#   핀(state/grok-tui-<name>.session-id) = 79dfae94… / 그 chat_history 마지막 = 01:02
#   살아있는 대화 = 01a02f5d-a3af-★7ca1(UUIDv7 = 그록이 새로 연 대화) / 13:41 까지 기록
# 즉 그록 TUI 가 도중 새 대화로 갈아탔는데 브릿지는 기동 때 적은 파일을 계속 읽었다.
# ★답이 없던 게 아니라 다른 일기장을 본 것이다. 그록 프로세스 argv 는 여전히
# `--session-id 79dfae94` 라 argv 로도 추적이 안 된다(실측).
#
# ★작업 노드 구조 신호(escalation T-260824-027): 이 표면 수리 4건
#   (T-260823-007/-048/-051, T-260824-001)이 전부 ★회수 창을 넓히는 층이고
#   「보는 파일이 맞나」를 묻는 층은 0건이었다. 그래서 계속 안 고쳐졌다.
#
# ★함부로 따라가지 않는다 — T-260822-074 의 판단을 뒤집지 않는다.
#   그 티켓은 "새 폴더를 멋대로 따라가면 잘못된 대화를 집을 수 있다" 며 추종을 거부했고
#   그 우려는 여전히 옳다(같은 cwd 에 `gg local` 등 평행 세션이 생길 수 있다).
#   그래서 ★증거가 모호하지 않을 때만 따라간다. 조건 넷을 모두 만족해야 한다:
#     ① 핀한 대화가 죽어 있다 (FOLLOW_STALE_SEC 동안 무기록) — 살아있는 대화는 안 뺏는다
#     ② 핀보다 ★엄격히 최신인 후보가 있다
#     ③ 그런 후보가 ★정확히 하나다 (둘 이상이면 모호 → 안 따라간다)
#     ④ 그 후보가 최근에 쓰였다 (FOLLOW_FRESH_SEC 이내)
#   하나라도 어긋나면 추종하지 않고 ★진단만 돌려준다. 그 진단은 타임아웃 문구에 실려
#   나간다 — 이 사고의 진짜 피해는 잘린 것이 아니라 ★조용히 잘린 것이었다.
# 선택자 (T-261007-012): 같은 cwd 에서 더 최근에 쓰인 폴더를 후보로 고르지 않는다.
# 입력 pane 프로세스와 active_sessions 의 session_id 가 같을 때만 핀을 유지하거나 옮긴다.
# 같은 pid 의 session_id 변경은 따라간다. 소유가 없거나 둘 이상이면 다른 세션을 고르지 않는다.
TUI_FOLLOW_STALE_SEC = int_env("GRB_TUI_FOLLOW_STALE_SEC", 90, minimum=1)
TUI_FOLLOW_FRESH_SEC = int_env("GRB_TUI_FOLLOW_FRESH_SEC", 3600, minimum=1)
# ★실패 ★순간의 추종·회수 (T-260825-003).
#   위 조건 ④(후보가 FRESH_SEC 이내)는 ★발사 직전 판정에서 함정이 된다 — 레인이 한 시간만
#   쉬면 살아있는 대화도 창 밖으로 밀려 후보 0개가 되고, 브릿지는 죽은 일기장을 계속 본다.
#   그런데 그록이 답을 쓰는 순간 그 대화는 fresh 가 되고, 실패 직전의 tui_rotation_diagnosis()
#   는 그제서야 rotated 를 말한다. ⇒ ★판정이 이르고 진단은 늦다. 그 사이에서 답이 통째로
#   버려진다. 이 스위치가 그 틈을 닫는다: 진단이 rotated 를 말하는 자리에서 핀을 옮기고,
#   살아있는 일기장에서 ★이 질문의 답을 건져 배달한다.
TUI_RESCUE_ON_ROTATION = bool_env("GRB_TUI_RESCUE_ON_ROTATION", True)


def _tui_sessions_root():
    return os.path.join(
        os.path.expanduser(GROK_SESSIONS_DIR),
        urllib.parse.quote(ensure_chat_cwd(), safe=""),
    )


def _history_stat(session_uuid):
    """일기장 상태. 0.0 하나로 없음·못 읽음·아직 안 씀을 뭉개지 않는다 (T-260824-041).

    반환 = (kind, mtime)
      ok          파일이 있고 내용이 있다 (mtime > 0)
      empty       세션 폴더는 있는데 일기장이 없거나 0바이트 — 방금 켬
      missing     세션 폴더 자체가 없다 — 핀이 가리키는 대화가 사라짐
      unreadable  권한 등 OSError — 없다고 단정하지 않는다 (T-260824-039 동형)
    """
    if not session_uuid:
        return ("missing", 0.0)
    # 옛 sessions/<cwd>/<uuid>/chat_history.jsonl 과 Grok 4.7 새 전사를 둘 다 잰다(T-261219-044).
    #   한쪽만 재면 「옛 폴더만 있고 아직 안 씀」·「못 읽음」이 새 전사 쪽 「없음」에 묻혀 핀을 뺏는다.
    sid = session_uuid.strip()
    kinds = [
        _history_stat_one(os.path.join(_tui_sessions_root(), sid, "chat_history.jsonl")),
        _history_stat_one(_agent_transcript_path(sid)),
    ]
    # 새 그록의 session.sqlite 는 있을 때만 잰다. 없는 것을 「아직 안 씀」으로 세면 옛 판의 판정이 달라진다.
    store = _session_store_path(sid)
    if _is_session_store(store) and os.path.isfile(store):
        kind, mtime = _history_stat_one(store)
        # 그록은 새 글을 먼저 -wal 에 쓴다. 본 파일의 시각만 보면 살아 있는 대화가 죽어 보인다.
        wal = _history_stat_one(store + "-wal")
        kinds.append((kind, max(mtime, wal[1]) if kind == "ok" else mtime))
    for want in ("ok", "unreadable", "empty"):
        hits = [k for k in kinds if k[0] == want]
        if hits:
            return max(hits, key=lambda k: k[1])
    return ("missing", 0.0)


def _history_stat_one(path):
    if not path:
        return ("missing", 0.0)
    session_dir = os.path.dirname(path)
    try:
        st = os.stat(path)
    except FileNotFoundError:
        try:
            if os.path.isdir(session_dir):
                return ("empty", 0.0)
        except OSError:
            return ("unreadable", 0.0)
        return ("missing", 0.0)
    except OSError:
        return ("unreadable", 0.0)
    if st.st_size == 0:
        return ("empty", float(st.st_mtime))
    return ("ok", float(st.st_mtime))


def _tmux_pane_pid():
    """입력 pane 의 pid. 못 읽으면 0. 다른 세션을 대신 고르지 않는다."""
    try:
        result = _tmux("display-message", "-p", "-t", TMUX_PANE, "#{pane_pid}")
    except Exception:  # noqa: BLE001
        return 0
    if getattr(result, "returncode", 1) != 0:
        return 0
    text = (getattr(result, "stdout", "") or "").strip()
    if not text.isdigit():
        return 0
    return int(text)


def _read_process_tree():
    """pid → ppid. 실패는 None. 빈 결과는 트리가 비었다는 뜻이다."""
    try:
        result = subprocess.run(
            ["ps", "-ax", "-o", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    tree = {}
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            tree[int(parts[0])] = int(parts[1])
        except ValueError:
            continue
    return tree


def _input_pane_session_owner():
    """입력 pane 프로세스가 이 cwd 에서 소유한 session_id.

    반환 verdict: bound | ambiguous | unknown.
    pane pid 가 active_sessions 에 있으면 그 세션이다. ps 가 죽어도 이 일치는 유지한다.
    아니면 조상 8단계와 자손 64명 안에서 소유 세션이 정확히 하나일 때만 bound.
    """
    owners = _active_sessions_for_cwd()
    pane_pid = _tmux_pane_pid()
    if pane_pid and pane_pid in owners:
        return {
            "verdict": "bound",
            "pid": pane_pid,
            "session_id": owners[pane_pid],
            "why": "입력 pane 의 pid 가 이 cwd 세션 소유와 같다",
        }
    if not pane_pid or not owners:
        return {
            "verdict": "unknown",
            "pid": pane_pid or 0,
            "session_id": "",
            "why": "입력 pane 의 프로세스 소유를 정하지 못했다",
        }
    tree = _read_process_tree()
    if not tree:
        return {
            "verdict": "unknown",
            "pid": pane_pid,
            "session_id": "",
            "why": "프로세스 트리를 읽지 못해 다른 세션을 고르지 않는다",
        }
    found = []

    def add(pid):
        sid = owners.get(pid)
        if sid and sid not in found:
            found.append(sid)

    cur = pane_pid
    for _ in range(8):
        parent = tree.get(cur) or 0
        if not parent or parent == cur or parent <= 1:
            break
        add(parent)
        cur = parent
    children = {}
    for pid, parent in tree.items():
        children.setdefault(parent, []).append(pid)
    queue = [pane_pid]
    seen = {pane_pid}
    while queue and len(seen) <= 64:
        node = queue.pop(0)
        for child in children.get(node, []):
            if child in seen or len(seen) >= 64:
                continue
            seen.add(child)
            queue.append(child)
            add(child)
    if len(found) == 1:
        return {
            "verdict": "bound",
            "pid": pane_pid,
            "session_id": found[0],
            "why": "입력 pane 의 프로세스 트리에서 세션 소유가 하나다",
        }
    if len(found) > 1:
        return {
            "verdict": "ambiguous",
            "pid": pane_pid,
            "session_id": "",
            "why": f"입력 pane 의 프로세스 트리에 세션 소유가 {len(found)}개다",
        }
    return {
        "verdict": "unknown",
        "pid": pane_pid,
        "session_id": "",
        "why": "입력 pane 의 프로세스 트리에 이 cwd 세션이 없다",
    }


def tui_session_rotation():
    """입력 pane 의 세션 소유와 핀이 같은지 본다.

    반환 = dict(pin, pin_mtime, live, live_mtime, verdict, why)
      verdict: "ok"         핀이 그 프로세스의 세션이다. 또는 핀을 빼앗지 않는다.
               "rotated"    같은 프로세스의 session_id 가 핀과 다르다.
               "ambiguous"  소유 세션이 둘 이상이라 고르지 않는다.
               "unknown"    소유 증거가 없다. 다른 세션을 임의로 고르지 않는다.
    같은 cwd 의 최근 기록은 이유가 되지 않는다.
    """
    pin = tui_session_id()
    kind, pin_mtime = _history_stat(pin) if pin else ("missing", 0.0)
    out = {"pin": pin, "pin_mtime": pin_mtime, "pin_kind": kind,
           "live": "", "live_mtime": 0.0, "verdict": "ok", "why": ""}

    if not pin:
        out["why"] = "핀이 비어 있다"
        return out
    # 못 읽으면 「없다」고 단정하지 않는다 — 추종을 열지 않는다.
    if kind == "unreadable":
        out["why"] = "핀한 대화의 일기장을 못 읽었다 — 없다고 단정하지 않는다"
        return out
    # 방금 켠 세션(폴더만 있고 첫 줄 전)을 죽었다고 보고 뺏지 않는다.
    if kind == "empty":
        out["why"] = "핀한 대화가 아직 기록 중이다"
        return out
    try:
        owner = _input_pane_session_owner()
    except Exception as exc:  # noqa: BLE001
        out["verdict"] = "unknown"
        out["why"] = f"입력 pane 소유 판정 실패({exc}) — 다른 세션을 고르지 않는다"
        return out
    if owner["verdict"] == "bound":
        sid = owner["session_id"]
        live_kind, live_mtime = _history_stat(sid)
        out["live"] = sid
        out["live_mtime"] = live_mtime if live_kind == "ok" else 0.0
        if sid == pin:
            out["why"] = owner["why"]
            return out
        out["verdict"] = "rotated"
        out["why"] = owner["why"] + " — 핀을 그 세션으로 맞춘다"
        return out
    out["verdict"] = owner["verdict"] if owner["verdict"] in ("ambiguous", "unknown") else "unknown"
    out["why"] = (
        owner["why"]
        + f" — 최근 {TUI_FOLLOW_FRESH_SEC}s 기록이나 {TUI_FOLLOW_STALE_SEC}s 정지로 "
        "다른 세션을 고르지 않는다"
    )
    return out


def tui_rotation_diagnosis(rot=None):
    """사람이 읽는 한 줄 진단. 조용한 타임아웃을 막는 것이 목적이다."""
    rot = rot or tui_session_rotation()
    if rot["verdict"] == "ok":
        return ""
    def _ts(v):
        return time.strftime("%H:%M:%S", time.localtime(v)) if v else "없음"
    return (
        f"★브릿지가 보는 대화가 갈렸다({rot['verdict']}) — "
        f"핀={rot['pin'][:8]}… 마지막기록={_ts(rot['pin_mtime'])} / "
        f"살아있는쪽={rot['live'][:8] or '?'}… 마지막기록={_ts(rot['live_mtime'])}. "
        f"{rot['why']}"
    )


def tui_follow_session_rotation():
    """조건을 만족할 때만 핀을 살아있는 세션으로 옮긴다. 옮겼으면 새 uuid 를 반환."""
    rot = tui_session_rotation()
    if rot["verdict"] != "rotated":
        return ""
    try:
        # 되돌릴 수 있게 옛 핀을 남긴다 (원칙 7). _write 는 tmp+os.replace —
        # open(..., "w") 는 열자마자 잘라 실패 시 핀이 빈 문자열이 된다 (T-260824-041).
        _write(TUI_SESSION_ID_FILE + ".prev", rot["pin"])
        _write(TUI_SESSION_ID_FILE, rot["live"])
    except OSError as exc:
        print(f"{TUI_LOG_KEY} 세션 추종 실패: {exc}", file=sys.stderr)
        return ""
    print(
        f"{TUI_LOG_KEY} 세션 추종 {rot['pin']} → {rot['live']} ({rot['why']})",
        file=sys.stderr,
    )
    return rot["live"]


def _agent_transcript_path(session_uuid):
    """Grok 4.7 대화 파일. 옛 chat_history.jsonl 이 없는 세션은 여기만 자란다.

    프로젝트 폴더 이름은 cwd 의 앞 슬래시를 빼고 나머지 슬래시를 하이픈으로 바꾼 것이다.
    예: /home/<사용자> → home-<사용자>.
    """
    sid = (session_uuid or "").strip()
    if not sid:
        return ""
    try:
        cwd = ensure_chat_cwd().replace("\\", "/")
    except Exception:  # noqa: BLE001
        return ""
    project = cwd.lstrip("/")
    if len(project) >= 2 and project[1] == ":":
        project = project[2:].lstrip("/")
    project = project.replace("/", "-")
    if not project:
        return ""
    return os.path.join(
        os.path.expanduser(GROK_AGENT_PROJECTS_DIR), project, "agent-transcripts", sid, sid + ".jsonl",
    )


def _session_store_path(session_uuid):
    """새 그록(2.0)이 이 대화를 담는 session.sqlite. 훅이 없어도 생긴다 (T-261225-088)."""
    sid = (session_uuid or "").strip()
    if not sid or "/" in sid or "\\" in sid or sid in (".", ".."):
        return ""
    return os.path.join(os.path.expanduser(GROK_AGENT_SESSIONS_DIR), sid, _session_store.FILE_NAME)


def _is_session_store(path):
    return bool(path) and os.path.basename(path) == _session_store.FILE_NAME


_STORE_LOCK = threading.Lock()
_STORE_READERS = {}  # 경로 → [읽는 이, 마지막으로 읽은 줄들, 마지막 읽기가 됐는가]
_STORE_READERS_MAX = 8


def _read_store_rows(path):
    """session.sqlite 의 말을 일기장 줄 꼴로 준다. 못 읽은 때는 마지막으로 읽은 것을 그대로 준다.

    잠겼다고 빈 목록을 주면 부르는 쪽이 「대화가 줄었다」로 읽고 기준선과 커서를 0 으로 되돌린다.
    그러면 지난 답이 다시 나간다. 다음 폴이 다시 읽는다.
    """
    with _STORE_LOCK:
        entry = _STORE_READERS.get(path)
        if entry is None:
            while len(_STORE_READERS) >= _STORE_READERS_MAX:
                _STORE_READERS.pop(next(iter(_STORE_READERS)))
            entry = _STORE_READERS[path] = [_session_store.SessionStore(path), [], False]
        records = entry[0].read()
        entry[2] = records is not None
        if records is not None:
            entry[1] = [_normalize_history_row(record) for record in records]
        return list(entry[1])


def _history_read_ok(path):
    """방금 읽은 줄이 지금 파일의 것인가. jsonl 은 늘 그렇다. session.sqlite 는 잠기면 옛 것을 준다."""
    if not _is_session_store(path):
        return True
    with _STORE_LOCK:
        entry = _STORE_READERS.get(path)
        return bool(entry and entry[2])


def _file_size(path):
    if not path:
        return 0
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _resolved_history_path(session_uuid):
    """답이 실제로 쌓이는 파일을 고른다.

    옛 파일에 글이 있으면 옛 파일(옛 판에서 만든 세션을 resume 한 제어 노드·macOS 노드, 12/19 실측).
    옛 파일이 없거나 비면 새 전사 — 새 전사가 아직 안 생긴 새 대화의 첫 질문도 여기다.
    대기 루프는 경로를 붙여넣기 때 한 번만 정하므로, 이때 옛 경로를 고르면 그 턴은
    끝까지 없는 파일을 보다 180초 무진전으로 잘린다(T-261219-044).
    """
    sid = (session_uuid or "").strip()
    legacy = ""
    if sid:
        legacy = os.path.join(_tui_sessions_root(), sid, "chat_history.jsonl")
    if _file_size(legacy) > 0:
        return legacy
    # 새 그록(2.0)은 session.sqlite 가 정본이다. 훅이 없으면 agent-transcripts 가 아예 안 생겨서
    # 답을 한 번도 못 받았다 (T-261225-088). 둘 다 있어도 한 파일만 읽으므로 같은 답이 두 번 가지 않는다.
    store = _session_store_path(sid)
    if store and os.path.isfile(store):
        return store
    agent = _agent_transcript_path(sid)
    if agent:
        return agent
    return legacy


def _history_session_id(path):
    """일기장 경로의 세션 uuid. 옛 <uuid>/chat_history.jsonl 과 새 <uuid>/<uuid>.jsonl 둘 다."""
    if not path:
        return ""
    folder = os.path.basename(os.path.dirname(path))
    name = os.path.basename(path)
    if name == "chat_history.jsonl" or name == folder + ".jsonl" or name == _session_store.FILE_NAME:
        return folder
    return ""


def tui_history_path():
    """세션 일기장. 옛 구조는 sessions/<cwd>/<uuid>/chat_history.jsonl 이다.

    Grok 4.7 부터 그 파일이 없고 agent-transcripts/<uuid>.jsonl 만 자란다.
    없는 파일을 보면 화면에는 답이 있는데 180초 무진전으로 잘린다.
    """
    return _resolved_history_path(tui_session_id())


def _tmux(*args, input_text=None):
    cmd = [TMUX_BIN, "-L", TMUX_SOCKET, *args]
    kwargs = {"capture_output": True, "text": True, "timeout": 15}
    if input_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_text
    return subprocess.run(cmd, **kwargs)


def tui_session_alive():
    try:
        return _tmux("has-session", "-t", TMUX_SESSION).returncode == 0
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} has-session 실패: {exc}", file=sys.stderr)
        return False


def tui_dead_message():
    return (
        f"tmux 그록 세션이 없다(socket={TMUX_SOCKET} session={TMUX_SESSION}) — "
        f"{TUI_LAUNCHER} 로 기동해라. "
        "headless 폴백은 GRB_TUI_FALLBACK_HEADLESS=1 로 명시할 때만 돈다."
    )


def slash_token(text):
    """텔레그램 한 줄 슬래시 명령 토큰. clb slash_token 과 같은 계약.

    `/clear`, `/clear@bot`, ` /NEW  ` → `/clear`/`/new`.
    개행이 있거나 맨 앞이 / 가 아니면 평문("").
    """
    stripped = (text or "").strip()
    if "\n" in stripped or not stripped.startswith("/"):
        return ""
    return stripped.split(maxsplit=1)[0].split("@", 1)[0].lower()


def tui_launcher_bin():
    """기동면 실경로. 공개판은 브릿지와 같은 폴더, 내부 repo 는 scripts/ 옆.

    GRB_TUI_LAUNCHER 는 테스트 스텁·운영자 오버라이드. 건강감시 스크립트와 같은 이름.
    """
    return env("GRB_TUI_LAUNCHER") or os.path.join(SCRIPT_DIR, "grok-tui-session-start.sh")


def restart_tui_session():
    """기동면 --force 로 상주 TUI 를 새로 세운다. 새 uuid 가 상태파일에 박힌다.

    /clear 를 창에 붙여넣지 않는 이유 = 그록 TUI 의 /clear=/new 는 새 UUIDv7
    대화를 열고, 브릿지는 기동 때 박은 session-id 파일만 본다(T-260822-074).
    새 폴더를 멋대로 따라가면 잘못된 대화를 집을 수 있어 쓰지 않는다.
    """
    launcher = tui_launcher_bin()
    if not os.path.isfile(launcher):
        raise GrokExecError(f"TUI 기동면이 없다({launcher})")
    try:
        proc = subprocess.run(
            [launcher, "--force"],
            capture_output=True,
            text=True,
            timeout=TUI_RESTART_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise GrokExecError(f"TUI 재기동 시간 초과: {exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:400]
        raise GrokExecError(
            f"TUI 재기동 실패 rc={proc.returncode}: {err or 'stderr 비어 있음'}"
        )
    sid = tui_session_id()
    if not sid:
        raise GrokExecError(f"TUI 재기동 후 uuid 가 없다({TUI_SESSION_ID_FILE})")
    print(f"{TUI_LOG_KEY} /clear 재기동 uuid={sid}", file=sys.stderr)
    return sid


def awaiting_human_path():
    """/clear 뒤 사람 텔레그램 글이 오기 전, 기계 주입을 막는 깃발 (T-260828-018)."""
    return os.path.join(STATE_DIR, f"grok-tui-{NAME}.awaiting-human")


def set_awaiting_human():
    path = awaiting_human_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"{time.time()}\n")


def clear_awaiting_human():
    try:
        os.remove(awaiting_human_path())
    except FileNotFoundError:
        pass


def is_awaiting_human():
    return os.path.isfile(awaiting_human_path())


def drain_pending_jobs():
    """워커가 아직 안 집인 JOBS 를 비운다. 반환 = 버린 건수."""
    dropped = 0
    while True:
        try:
            JOBS.get_nowait()
        except queue.Empty:
            break
        try:
            JOBS.task_done()
        except ValueError:
            pass
        dropped += 1
    return dropped


def forget_suggested_replies():
    """클리어 전 확인버튼은 이전 세션 것이다. 저장을 비우면 콜백이 빈 문구가 된다."""
    _write_suggested_store({})


def handle_tui_reset(source="telegram", task_id=None):
    """TUI 레인 /clear|/new — 붙여넣지 않고 창을 다시 세운다.

    T-260825-003: ingest 는 줄을 건너뛰지만 이 함수가 GROK_LOCK 을 기다리면
      물린 잡이 탈출구를 막는다. 기본은 락을 기다리지 않는다. 물린 대기 루프는
      _TUI_RESET 을 보고 접힌다. 건질 답이 0인 경우가 이 경로의 전제다
      (오늘 실측: 핀한 대화가 죽어 있었다). GRB_TUI_RESET_STEAL=0 이면 종전.

    T-260828-018: 창만 새로 세우면 대기 잡·확인버튼·직후 배차가 빈 세션에서
      혼자 일을 시작한다. 큐를 비우고, 이전 확인버튼을 잊고, 사람 글이 올 때까지
      기계 주입을 막는다.
    """
    with _MODEL_PICKER_LOCK:
        _MODEL_PICKER.clear()
    _TUI_RESET.set()
    _TUI_LEFTOVER.clear()
    _close_local_progress()
    dropped = drain_pending_jobs()
    forget_suggested_replies()
    set_awaiting_human()
    if dropped:
        print(f"{TUI_LOG_KEY} /clear 대기잡 {dropped}건 폐기", file=sys.stderr)
    try:
        if TUI_RESET_STEAL:
            sid = restart_tui_session()
        else:
            with GROK_LOCK:
                sid = restart_tui_session()
    except GrokExecError as exc:
        mirror_error(source, str(exc), task_id=task_id)
        return
    # 옛 세션 커서에 남으면 새 일기장의 답을 건너뛴다 (T-260830-052).
    _tui_cursor_save(sid, 0)
    _tui_inflight_clear()
    notify_tui_cleared(task_id=task_id)


def tui_active_sessions_path():
    """그록이 지금 열어 둔 대화 목록. 계정 홈을 따른다 (T-260822-044).

    GRB_ACTIVE_SESSIONS_FILE 은 테스트 스텁. 라이브는 <GROK_HOME>/active_sessions.json.
    """
    override = env("GRB_ACTIVE_SESSIONS_FILE")
    if override:
        return override
    return os.path.join(os.path.expanduser(GROK_HOME_EFFECTIVE), "active_sessions.json")


def _read_active_sessions():
    try:
        with open(tui_active_sessions_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def _adopt_tui_session(sid):
    """핀을 새 uuid 로 옮긴다. 실패해도 카드 발신은 막지 않는다(가시성이 목적)."""
    old = tui_session_id()
    try:
        if old and old != sid:
            _write(TUI_SESSION_ID_FILE + ".prev", old)
        _write(TUI_SESSION_ID_FILE, sid)
    except OSError as exc:
        print(f"{TUI_LOG_KEY} /clear 핀 이동 실패: {exc}", file=sys.stderr)
        return False
    print(f"{TUI_LOG_KEY} /clear 핀 {old or '-'} → {sid}", file=sys.stderr)
    return True


def notify_tui_cleared(task_id=None):
    """클리어 확인 1통. kind=final — ack 는 R-C5 가 본문을 버리고 이모지 1자만 보낸다.

    (실사고: 폰 /clear 확인이 부엉이만 큼직하게 찍힘, T-260823-025).
    """
    local_print(tr(TUI_CLEAR_CONFIRM))
    deliver_mesh_event("final", tr(TUI_CLEAR_CONFIRM), task_id=task_id)


def _active_sessions_for_cwd():
    """이 브릿지 cwd 의 (pid → session_id). cwd 가 다른 그록(서브에이전트 등)은 버린다."""
    try:
        cwd = os.path.realpath(ensure_chat_cwd())
    except OSError:
        return {}
    out = {}
    for row in _read_active_sessions():
        if not isinstance(row, dict):
            continue
        row_cwd = row.get("cwd") or ""
        if not row_cwd:
            continue
        try:
            if os.path.realpath(row_cwd) != cwd:
                continue
        except OSError:
            continue
        sid = str(row.get("session_id") or "").strip()
        if not sid:
            continue
        try:
            pid = int(row.get("pid"))
        except (TypeError, ValueError):
            continue
        out[pid] = sid
    return out


def watch_tui_local_clear():
    """같은 pid 의 session_id 가 바뀌면 터미널 /clear|/new 다.

    반환 = 이번에 보낸 카드 수(0 또는 1+). 헤드리스는 0.
    첫 관측은 기준선만 찍고 카드를 안 보낸다 — 기동 직후 살아있는 대화를
    '방금 클리어'로 오인하면 안 된다.
    """
    global _TUI_CLEAR_BASELINED
    if CHAT_LANE != "tui":
        return 0
    now = _active_sessions_for_cwd()
    if not _TUI_CLEAR_BASELINED:
        _TUI_CLEAR_SEEN.clear()
        _TUI_CLEAR_SEEN.update(now)
        _TUI_CLEAR_BASELINED = True
        return 0
    sent = 0
    for pid, sid in now.items():
        old = _TUI_CLEAR_SEEN.get(pid)
        if old and old != sid:
            _adopt_tui_session(sid)
            notify_tui_cleared()
            sent += 1
    _TUI_CLEAR_SEEN.clear()
    _TUI_CLEAR_SEEN.update(now)
    return sent


def tui_local_clear_ticker():
    """active_sessions.json 을 주기적으로 본다. 예외 1회가 감시를 죽이면 안 된다."""
    while True:
        time.sleep(TUI_CLEAR_WATCH_INTERVAL)
        try:
            sent = watch_tui_local_clear()
            if sent:
                print(f"{TUI_LOG_KEY} local /clear 카드 {sent}통", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"{TUI_LOG_KEY} local /clear 감시 실패: {exc}", file=sys.stderr)


def _normalize_history_row(row):
    """Grok 4.7 전사를 옛 일기장 꼴로 맞춘다.

    새 줄은 role + message.content[] 다. 브릿지는 type + content 문자열 + tool_calls 를 본다.
    """
    if not isinstance(row, dict):
        return row
    if row.get("type") in ("user", "assistant", "tool_result"):
        return row
    role = row.get("role")
    message = row.get("message") if isinstance(row.get("message"), dict) else None
    if role not in ("user", "assistant") or not message:
        return row
    content = message.get("content")
    texts = []
    tool_calls = []
    parts = content if isinstance(content, list) else [content]
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif kind in ("tool_use", "tool_call"):
            arguments = part.get("input")
            if arguments is None:
                arguments = part.get("arguments")
            tool_calls.append({
                "id": str(part.get("id") or part.get("tool_use_id") or ""),
                "name": str(part.get("name") or ""),
                "arguments": arguments if isinstance(arguments, (dict, str)) else {},
            })
    out = dict(row)
    out["type"] = role
    out["content"] = "\n".join(text for text in texts if text).strip()
    if tool_calls:
        out["tool_calls"] = tool_calls
    return out


def _read_history_rows(path):
    """일기장을 관대하게 읽는다. 쓰는 중 잘린 마지막 줄은 버린다."""
    if _is_session_store(path):
        return _read_store_rows(path)
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(_normalize_history_row(json.loads(line)))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return rows


def _tui_events_path(history_path):
    """그록이 턴 경계를 적는 곳 — chat_history.jsonl 옆 events.jsonl (4노드 실측, T-261013-033)."""
    return os.path.join(os.path.dirname(history_path), "events.jsonl")


_TURN_EVENTS_TAIL_BYTES = 262144
# 턴 안에서만 찍히는 기록. 경계 없이 이게 보이면 열린 턴인지 알 수 없다.
_TURN_ACTIVITY_EVENTS = (b'"phase_changed"', b'"loop_started"', b'"first_token"', b'"tool_started"',
                         b'"tool_completed"', b'"permission_requested"', b'"permission_resolved"')


def _events_tail_turn_state(path, size):
    """붙여넣기 직전 꼬리의 마지막 턴 경계 = "idle" | "open" | "unknown".

    경계가 없으면: 파일 전체를 읽었고 턴 활동 기록도 없을 때만 idle 이다 — /clear 뒤
    새 대화는 MCP 시작 기록만 있다(제어 노드 실기록 재생 76건).
    """
    if size <= 0:
        return "idle"
    start = max(0, size - _TURN_EVENTS_TAIL_BYTES)
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(size - start)
    except OSError:
        return "unknown"
    activity = False
    for raw in reversed(data.splitlines()):
        if b'"turn_' not in raw:
            activity = activity or any(marker in raw for marker in _TURN_ACTIVITY_EVENTS)
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        kind = row.get("type") if isinstance(row, dict) else None
        if kind == "turn_ended":
            return "idle"
        if kind == "turn_started":
            return "open"
    return "idle" if start == 0 and not activity else "unknown"


class _GrokTurnWatch:
    """이 잡의 그록 네이티브 턴 하나를 events.jsonl 로 묶는다 (T-261013-033).

    붙여넣기 직전 파일 끝 뒤의 첫 turn_started 가 이 잡의 턴이다. 그때 이미 열린 턴이
    있거나(터미널 작업 중) 꼬리에서 경계를 못 읽으면 묶지 않는다 — 그때는 종전 화면·
    히스토리 판정만 쓴다. 파일이 없으면 새 대화라 열린 턴이 없다.
    """

    def __init__(self, path, session_id):
        self.path = path
        self.session_id = str(session_id or "")
        self.turn = None
        self.ended = None
        self.lock = threading.Lock()
        try:
            self.offset = os.path.getsize(path)
        except OSError:
            self.offset = 0
            state = "idle"
        else:
            state = _events_tail_turn_state(path, self.offset)
        self.usable = state == "idle"

    def poll(self):
        """새로 붙은 완결 줄만 읽는다. 쓰는 중인 마지막 줄은 다음 폴로 미룬다."""
        with self.lock:
            if not self.usable or self.ended:
                return self
            try:
                if os.path.getsize(self.path) < self.offset:
                    # 파일이 바뀌어 짧아졌다 — 읽던 위치가 무의미하니 감시를 끈다.
                    self.usable = False
                    return self
                with open(self.path, "rb") as fh:
                    fh.seek(self.offset)
                    data = fh.read()
            except OSError:
                return self
            start = self.offset
            consumed = 0
            for raw in data.splitlines(keepends=True):
                if not raw.endswith(b"\n"):
                    break
                line_at = start + consumed
                consumed += len(raw)
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                kind = row.get("type")
                if kind == "turn_started" and self.turn is None:
                    sid = str(row.get("session_id") or "")
                    if self.session_id and sid and sid != self.session_id:
                        self.usable = False
                        break
                    self.turn = {"offset": line_at, "number": row.get("turn_number")}
                elif kind == "turn_started":
                    # 끝 기록 없이 다음 턴이 시작됐다(그록 재기동 등). 이 턴은 끝났고, 뒤에 오는
                    # 끝 기록은 다음 턴 것이다 — macOS 노드 실기록 재생에서 1건 실측.
                    self.ended = {"outcome": "superseded", "trigger": "", "at": time.time()}
                    break
                elif kind == "turn_ended" and self.turn is not None:
                    context = row.get("cancellation_context")
                    context = context if isinstance(context, dict) else {}
                    self.ended = {
                        "outcome": str(row.get("outcome") or ""),
                        "trigger": str(context.get("trigger") or context.get("reason") or ""),
                        "at": time.time(),
                    }
                    break
            self.offset = start + consumed
            return self

    @classmethod
    def open_turn(cls, path, session_id):
        """터미널에서 시작해 ★이미 열려 있는 턴을 묶는다 (T-261107-014).

        붙여넣기 뒤 첫 turn_started 를 기다리는 __init__ 과 달리, 꼬리에서 끝 기록이 없는
        마지막 turn_started 를 이 감시의 턴으로 삼는다. 열린 턴이 없거나 다른 세션 것이면
        None — 그때는 버튼을 붙이지 않는다(모르면 묶지 않는다, __init__ 과 같은 계약).
        """
        try:
            size = os.path.getsize(path)
        except OSError:
            return None
        start = max(0, size - _TURN_EVENTS_TAIL_BYTES)
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                data = fh.read(size - start)
        except OSError:
            return None
        if start:
            # 꼬리를 줄 중간에서 잘랐다 — 첫 조각은 버리고 다음 줄부터 읽는다.
            cut = data.find(b"\n")
            if cut < 0:
                return None
            start += cut + 1
            data = data[cut + 1:]
        wanted = str(session_id or "")
        turn = None
        consumed = 0
        for raw in data.splitlines(keepends=True):
            if not raw.endswith(b"\n"):
                break
            line_at = start + consumed
            consumed += len(raw)
            if b'"turn_' not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            if kind == "turn_started":
                sid = str(row.get("session_id") or "")
                if wanted and sid and sid != wanted:
                    turn = None
                    continue
                turn = {"offset": line_at, "number": row.get("turn_number")}
            elif kind == "turn_ended":
                turn = None
        if turn is None:
            return None
        watch = cls.__new__(cls)
        watch.path = path
        watch.session_id = wanted
        watch.turn = turn
        watch.ended = None
        watch.lock = threading.Lock()
        watch.offset = start + consumed
        watch.usable = True
        return watch


# ── 새 그록(2.0)의 턴 경계 = 화면 (T-261225-088) ─────────────────────────────
# 새 그록은 events.jsonl 을 쓰지 않는다. session.sqlite 와 agent-transcripts 에도 턴의 끝이 없다.
# 그래서 거절·취소로 말 없이 끝난 턴을 180초 무진전까지 기다렸고, 중지 단추도 못 붙였다.
# 화면에서 읽는 것은 「도는 중인가」뿐이다. 답은 읽지 않는다.
#   도는 표시 = 상태줄 끝의 [stop], 바닥의 Ctrl+c:cancel, 「N command still running」.
#   쉬는 화면 바닥의 Esc:cancel 은 넣지 않는다. 답 글에도 나올 수 있는 말이라 줄에서의 자리까지 맞춘다.
_SCREEN_WORKING = re.compile(
    r"\[stop\]\W*$"
    r"|\bctrl\+c:cancel\b"
    r"|^\W*\d+ (?:background )?(?:command|task|agent|subagent|workflow)s? still running\b",
    re.IGNORECASE | re.MULTILINE,
)
# 하위 작업을 멈출지 묻는 창과 멈추는 중인 화면. 쉬는 것이 아니다.
_SCREEN_BLOCKED = re.compile(r"\bstop them\?|^\W*cancelling\b", re.IGNORECASE | re.MULTILINE)
_SCREEN_BOX_ROW = re.compile(r"\s*[│╭╰]")
_SCREEN_LIVE_LINES = 16  # 위쪽은 지난 대화다
# 쉬는 화면이 두 번 이어 보이고 이만큼 이어지면 턴이 끝난 것이다. 프레임이 바뀌는 순간의 한 장은 거른다.
TUI_SCREEN_SETTLE = float_env("GRB_TUI_SCREEN_SETTLE", 2.0)
SCREEN_REST = "screen_rest"


def _turn_screen_state():
    """working | resting | unknown — 화면만 본다. 키는 안 보낸다.

    working = 턴이 돌거나, 질문·허가 카드가 답을 기다리거나, 멈추는 중이다.
    resting = 입력칸이 보이고 그런 표시가 하나도 없다. 입력칸이 안 보이면 모른다.
    """
    proc = _tmux("capture-pane", "-e", "-p", "-J", "-t", TMUX_PANE)
    if getattr(proc, "returncode", 1):
        return "unknown"
    captured = proc.stdout or ""
    raw_lines = captured.splitlines()
    shown = [line for line in (_strip_ansi(raw).replace("\u00a0", " ").rstrip() for raw in raw_lines)
             if line.strip()]
    if not shown:
        return "unknown"
    if ask_card_on_screen(captured):
        return "working"
    outside = [line for line in shown if not _SCREEN_BOX_ROW.match(line)]  # 입력칸에 친 글은 표시가 아니다
    live = "\n".join(outside[-_SCREEN_LIVE_LINES:])
    if _SCREEN_WORKING.search(live) or _SCREEN_BLOCKED.search(live):
        return "working"
    if any(_composer_parts(raw) is not None for raw in raw_lines):
        return "resting"
    return "unknown"


class _GrokScreenTurnWatch:
    """events.jsonl 이 없는 새 그록의 턴 하나를 화면으로 묶는다. _GrokTurnWatch 와 같은 모양이다.

    도는 표시를 한 번 본 뒤에야 끝을 판정한다. 그 뒤 쉬는 화면이 두 번 이어 보이고 TUI_SCREEN_SETTLE 동안
    이어지면 끝이다. 도는 표시를 못 봤으면 끝도 모른다 — 그때는 종전 무진전 판정이 받는다.
    끝으로 본 뒤에 도는 표시가 다시 보이면 끝을 거둔다. 답이 다 나오기 전에 놓지 않으려는 것이다.
    """

    def __init__(self, session_id, open_turn=False):
        self.path = ""
        self.session_id = str(session_id or "")
        self.turn = None
        self.ended = None
        self.lock = threading.Lock()
        self._rest_since = None
        self._rests = 0
        # 글을 넣기 전에 이미 도는 턴은 남의 것이다(창에서 시작한 턴). 그것을 이 잡의 턴으로 묶으면
        # 중지 단추가 남의 턴을 끊는다. open_turn 은 지금 도는 턴이 묶을 턴일 때만 준다.
        self.usable = open_turn or _turn_screen_state() != "working"

    def poll(self):
        with self.lock:
            if not self.usable:
                return self
            state = _turn_screen_state()
            now = time.time()
            if state == "working":
                if self.turn is None:
                    self.turn = {"offset": "screen:" + uuid.uuid4().hex[:12], "number": None}
                self.ended = None
                self._rest_since, self._rests = None, 0
            elif state == "resting" and self.turn is not None:
                self._rests += 1
                if self._rest_since is None:
                    self._rest_since = now
                if self.ended is None and self._rests >= 2 and now - self._rest_since >= TUI_SCREEN_SETTLE:
                    self.ended = {"outcome": SCREEN_REST, "trigger": "", "at": now}
            elif self.ended is None:
                # 화면을 못 읽었다. 세던 것을 버린다 — 모르는 동안은 쉰 것으로 세지 않는다.
                self._rest_since, self._rests = None, 0
            return self


def _turn_watch_for(history_path, session_id, open_turn=False):
    """이 대화의 턴 감시. 옛 그록은 events.jsonl, session.sqlite 를 쓰는 새 그록은 화면이다."""
    if _is_session_store(history_path):
        return _GrokScreenTurnWatch(session_id, open_turn=open_turn)
    return _GrokTurnWatch(_tui_events_path(history_path), session_id)


def _tui_prefer_session_store(path, baseline):
    """붙여넣을 때 없던 session.sqlite 가 생겼으면 그쪽을 본다. 반환 = (경로, 기준선, 옮겼는가).

    새 대화의 첫 글은 그 파일이 생기기 전에 들어갈 수 있다. 그때 고른 agent-transcripts 는 훅이 없으면
    끝까지 안 생긴다. 옮기는 것은 보던 파일이 아직 비어 있을 때뿐이다. 그래서 같은 답을 두 파일에서
    두 번 읽지 않는다.
    """
    if not path or _is_session_store(path) or _file_size(path) > 0:
        return path, baseline, False
    store = _session_store_path(_history_session_id(path))
    if not store or not os.path.isfile(store):
        return path, baseline, False
    print(f"{TUI_LOG_KEY} session.sqlite 가 생겼다 — 그 파일에서 답을 읽는다", file=sys.stderr)
    return store, 0, True


def _grok_public_assistant(row, session_id=""):
    if not isinstance(row, dict):
        return False
    if row.get("type") != "assistant":
        return False
    if row.get("role") not in (None, "assistant"):
        return False
    if any(row.get(key) for key in ("isSidechain", "is_sidechain", "isMeta", "is_meta",
                                   "parent_tool_use_id", "subagent_id", "synthetic_reason",
                                   "partial", "is_partial", "isPartial")):
        return False
    if row.get("channel") not in (None, "", "commentary", "final"):
        return False
    if session_id and row.get("session_id") not in (None, "", session_id):
        return False
    return True


def _tui_public_progress_text(row, session_id=""):
    if not _grok_public_assistant(row, session_id):
        return ""
    if row.get("channel") == "final":
        return ""
    if not row.get("tool_calls") and row.get("channel") != "commentary":
        return ""
    content = row.get("content")
    return content if isinstance(content, str) else ""


class _GrokPublicProgress:
    """Receipt-backed dedup; callers hold later cards and the final on a failed send."""

    def __init__(self, scope, task_id=None, session_id=""):
        self.scope = str(scope)
        self.task_id = task_id
        self.session_id = session_id
        self.sent = set()

    def send(self, raw):
        # Raw thinking/tool payloads never reach this adapter. Remove citation metadata
        # and mask secrets before the shared short-card formatter.
        raw = re.sub(r"<oai-mem-citation>.*?</oai-mem-citation>", "", raw, flags=re.S)
        raw = re.sub(r"<oai-mem-citation>.*$", "", raw, flags=re.S)
        safe = _turn_mirror.mask_secrets(raw).strip()
        text = _flow_progress.public_progress_text(safe)
        if not text:
            return True
        key = hashlib.sha256((self.scope + "\0" + safe).encode("utf-8")).hexdigest()
        with _PUBLIC_PROGRESS_LOCK:
            saved = _tui_json_load(PUBLIC_PROGRESS_FILE)
            sent = saved.get("sent", [])
            if not isinstance(sent, list):
                sent = []
            if key in self.sent or key in sent:
                return True
            try:
                result = deliver_mesh_event("report", text, task_id=self.task_id, request_progress=True)
            except Exception as exc:  # leave the row pending, without exposing its body
                print(f"{TUI_LOG_KEY} 공개 진행 발신 실패: {type(exc).__name__}", file=sys.stderr)
                return False
            if not _first_sent_message_id(result):
                return False
            self.sent.add(key)
            saved["sent"] = (sent + [key])[-512:]
            _tui_json_save(PUBLIC_PROGRESS_FILE, saved)
            return True

    def flush(self, rows):
        for row in rows:
            text = _tui_public_progress_text(row, self.session_id)
            if text and not self.send(text):
                return False
        return True


def _tui_final_answer_rows(rows):
    """최종답변 꼴 = assistant + content 가 비지 않은 문자열 + tool_calls 없음.

    실측 분포(제어 노드 대화형 세션 394행): reasoning 104 · tool_result 175 · assistant 104
    중 이 꼴은 5본뿐이다. reasoning·tool_result 를 답으로 오인하면 생각 중인 문장이
    사용자에게 날아간다.
    """
    finals = []
    for row in rows:
        if not _grok_public_assistant(row) or row.get("channel") == "commentary":
            continue
        if row.get("tool_calls"):
            continue
        content = row.get("content")
        if isinstance(content, str) and content.strip():
            finals.append(row)
    return finals


# ★사람이 친 발화만 고른다 (T-260824-036). 실측(그록 1.0.4 세션 로그): 사람 줄은
#   type=user 이고 content 블록 안에 <user_query>…</user_query> 로 감싸여 온다.
#   하네스가 끼워 넣는 줄은 synthetic_reason 이 붙거나 그 태그가 아예 없다 — 안 가리면
#   system-reminder 뭉치가 질문인 척 폰에 뜬다.
_USER_QUERY_OPEN = "<user_query>"
_USER_QUERY_CLOSE = "</user_query>"


def _tui_user_query_text(row):
    if not isinstance(row, dict) or row.get("type") != "user":
        return ""
    if row.get("synthetic_reason"):
        return ""
    content = row.get("content")
    blocks = content if isinstance(content, list) else [content]
    for block in blocks:
        text = block.get("text") if isinstance(block, dict) else block
        if not isinstance(text, str):
            continue
        start = text.find(_USER_QUERY_OPEN)
        if start < 0:
            continue
        end = text.find(_USER_QUERY_CLOSE, start)
        body = text[start + len(_USER_QUERY_OPEN) : end if end >= 0 else None]
        if body.strip():
            return strip_reply_style_instruction(body.strip())
    return ""


def _tui_is_background_completion(row):
    """A CLI task-completion notification starts its own non-human turn."""
    if not isinstance(row, dict) or row.get("type") != "user" or _tui_user_query_text(row):
        return False
    content = row.get("content")
    blocks = content if isinstance(content, list) else [content]
    for block in blocks:
        text = block.get("text") if isinstance(block, dict) else block
        if isinstance(text, str) and re.match(
            r'^\s*<system-reminder>\s*Background task\s+"[^"\n]+"\s+completed\b', text
        ):
            return True
    return False


# 남의 턴이 먼저 시작됐다는 표지 — 배경 작업 완료·알림 비우기·끼어들기 (T-261013-033).
_FOREIGN_TURN_REASONS = ("task_completed", "notification_drain", "interjection")


def _tui_turn_owner(rows, request_text):
    """붙여넣기 뒤 첫 턴 시작 행이 이 잡의 질문이면 True, 남의 것이면 False, 아직 모르면 None.

    events.jsonl 의 첫 turn_started 가 이 잡의 턴이라는 가정은, 붙여넣기 직전 1~2초 사이에
    배경 작업 완료 턴이나 터미널 입력이 먼저 시작되면 깨진다(검토 지적). 대화 기록은 턴
    순서대로 쌓이므로 첫 턴 시작 행이 이 질문일 때만 그 턴을 이 잡의 턴으로 본다.
    """
    needle = (request_text or "").strip()
    if not needle:
        return None
    for row in rows:
        query = _tui_user_query_text(row)
        if query:
            return query == needle
        if _tui_is_background_completion(row) or (
            isinstance(row, dict) and row.get("synthetic_reason") in _FOREIGN_TURN_REASONS
        ):
            return False
    return None


def _tui_answer_origin(rows, position):
    """Return the nearest request boundary without crossing a task completion."""
    for index in range(position - 1, -1, -1):
        question = _tui_user_query_text(rows[index])
        if question:
            return index, question, False
        if _tui_is_background_completion(rows[index]):
            return index, "", True
    return -1, "", False


def _tui_request_rows_after(rows, position):
    following = rows[position + 1:]
    for stop, row in enumerate(following):
        if _tui_user_query_text(row) or _tui_is_background_completion(row):
            return following[:stop]
    return following


def _tui_background_answer_text(text):
    return "[" + tr("백그라운드 작업 결과") + "]\n\n" + text


def _tui_final_answer_indices(rows):
    """최종답이 몇 번째 행인지. 질문 짝을 뒤로 찾으려면 위치가 필요하다.

    판정 규칙은 재현하지 않고 _tui_final_answer_rows 에 그대로 묻는다 — 같은 규칙을
    두 곳에 두면 한쪽만 고쳐져 생각 중인 문장이 답으로 새는 길이 생긴다.
    """
    return [idx for idx, row in enumerate(rows) if _tui_final_answer_rows([row])]


def _tui_tool_call_names(rows):
    return [item["name"] for item in _tui_tool_call_details(rows)]


def _tui_tool_arguments(raw):
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _tui_target_summary(arguments):
    """도구 인자에서 폰에 안전한 대상만 고른다. URL 쿼리·민감 키는 싣지 않는다."""
    if not isinstance(arguments, dict):
        return ""

    def _value(key):
        value = arguments.get(key)
        if isinstance(value, (str, int, float)) and value is not None:
            return " ".join(str(value).split())
        return ""

    for key in ("url", "path", "target_file", "command", "query", "pattern", "element", "description"):
        # api_key/token/password/secret 같은 키는 후보에 추가되더라도 폰으로 내보내지 않는다.
        if any(secret in key.lower() for secret in ("token", "password", "secret", "key")):
            continue
        value = _value(key)
        if not value:
            continue
        if key == "url":
            parsed = urllib.parse.urlsplit(value)
            value = parsed.hostname or os.path.basename(parsed.path.rstrip("/"))
        elif key in ("path", "target_file"):
            value = os.path.basename(value.rstrip("/")) or value
        elif key == "command" and any(
            secret in value.lower()
            for secret in ("token", "password", "secret", "api_key", "api-key")
        ):
            continue
        if value:
            return value if len(value) <= 40 else value[:39].rstrip() + "…"
    return ""


def _tui_tool_call_detail(call):
    arguments = _tui_tool_arguments(call.get("arguments"))
    outer_name = str(call.get("name") or "?")
    display_name = outer_name
    target_arguments = arguments
    if outer_name == "use_tool":
        display_name = str(arguments.get("tool_name") or "").strip() or "도구"
        nested = _tui_tool_arguments(arguments.get("tool_input"))
        target_arguments = nested or arguments
    return {
        "id": str(call.get("id") or ""),
        "name": display_name,
        "summary": _tui_target_summary(target_arguments),
    }


def _tui_tool_call_details(rows):
    details = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for call in row.get("tool_calls") or []:
            if isinstance(call, dict):
                details.append(_tui_tool_call_detail(call))
    return details


def _tui_open_tool_calls(rows):
    """결과가 아직 안 온, id 있는 호출의 최신 표시 정보를 돌려준다."""
    pending = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("type") == "tool_result":
            tool_call_id = str(row.get("tool_call_id") or "")
            if tool_call_id:
                pending.pop(tool_call_id, None)
            continue
        for call in row.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            detail = _tui_tool_call_detail(call)
            if detail["id"]:
                pending[detail["id"]] = detail
    return pending


# 그록 TUI busy 마커 (실캡처 2026-08-27 제어 노드·macOS 노드): 턴 중엔 스피너 상태줄에 "[stop]",
# 푸터에 "Esc:cancel" 이 뜨고 idle 이면 둘 다 사라진다. Claude/Codex 용 정본 판정기
# (tmux-repl-busy.sh)는 이 마커를 모른다 — 그록 레인은 여기서 직접 본다.
# ★백그라운드 명령 대기도 busy 다 (T-260829-019, 실캡처 2026-08-29 제어 노드): 턴이
#   run_terminal_command 백그라운드 명령을 띄우고 완료를 기다리는 동안 [stop]·Esc:cancel
#   은 둘 다 사라지고 상태줄 「◎ N command(s) still running · send a message to
#   interrupt」만 남는다. 이걸 idle 로 읽으면 산 턴이 「취소·중단」으로 오판된다
#   (실사고 8/29 11:11~11:21 제어 노드·macOS 노드 — 790건 스윕 대기 중 dead-turn 컷,
#   그록은 11:37 에도 진행 보고). pane 폭 절단이 문구 뒤쪽을 자르므로(실캡처
#   「…send a message to i」) 마커는 줄 앞쪽 구절로 잡는다. 단·복수를 각각 등재한다 —
#   「command still running」은 「commands still running」의 부분문자열이 아니다.
#   잔여 리스크(의도적 수용): 취소된 턴이 고아 백그라운드 명령을 남기면 이 마커가
#   busy 를 유지해 대기가 총 상한(TUI_ANSWER_TIMEOUT)까지 늘 수 있다 — 산 턴을
#   자르는 비용이 더 크다는 기존 fail-safe 방향(_tui_repl_idle_probe docstring)과 같다.
_TUI_BUSY_MARKERS = (
    "[stop]",
    "Esc:cancel",
    "command still running",
    "commands still running",
)
# 제출 확인용. Esc:cancel 은 idle 입력칸 바닥에도 있어 턴 시작 증거가 아니다
# (T-260830-052 — 그걸 busy 로 치면 T-260830-045 가 풀린다).
_TUI_TURN_STARTED_MARKERS = (
    "[stop]",
    "command still running",
    "commands still running",
)


def _tui_repl_idle_probe():
    """★죽은 턴 판정용 REPL idle 실측 (T-260827-022).

    화면에서 읽는 것은 busy ★상태뿐이다 — 답 본문을 화면에서 읽지 않는 crb 계약
    (run_grok_tui docstring)은 그대로다. 상태 판독은 배차 preflight 가 이미 쓰는
    계기 축이다.

    fail-safe = ★모르면 busy 다: capture 실패·빈 pane(살아있는 TUI 는 빈 화면이
    없다)이면 False 로 대기를 유지한다. 죽은 턴을 못 놓는 비용(총 상한까지 인질)보다
    산 턴을 자르는 비용이 크다 — 0·초록을 믿기 전에 계기 생존 증명(원칙 6).
    """
    if not TUI_DEAD_TURN_PROBE:
        return False
    try:
        proc = _tmux("capture-pane", "-p", "-J", "-t", TMUX_PANE)
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} idle probe capture 실패: {exc}", file=sys.stderr)
        return False
    if proc.returncode != 0:
        return False
    screen = proc.stdout or ""
    if not screen.strip():
        return False
    return not any(marker in screen for marker in _TUI_BUSY_MARKERS)


def _tui_repl_shows_turn_started():
    """jsonl 이 늦을 때 턴이 시작됐는지 — 답 본문은 안 읽는다 (T-260830-052).

    빈 화면·capture 실패 = 시작 증거 없음. 죽은 턴 프로브의 fail-safe(모르면 busy)
    와 반대다. 증거가 없는데 제출됐다고 치면, 엔터가 안 먹은 칸을 놓친다.
    """
    try:
        proc = _tmux("capture-pane", "-p", "-J", "-t", TMUX_PANE)
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} turn-started capture 실패: {exc}", file=sys.stderr)
        return False
    if proc.returncode != 0:
        return False
    screen = proc.stdout or ""
    if not screen.strip():
        return False
    return any(marker in screen for marker in _TUI_TURN_STARTED_MARKERS)


def _tui_submit_took(path, baseline, prompt):
    """붙여넣은 뒤 히스토리에 새 행이 붙었으면 제출된 것이다.

    화면(capture-pane)은 보지 않는다 — 답 본문 스크레이핑 금지(T-260819-028 [G])와
    같은 경계다. 질문 user 행이 이상적이지만, 도구 호출 assistant 가 먼저 붙는
    실측도 있어 ★baseline 이후 아무 행이든★ 턴 시작으로 친다.
    """
    rows = _read_history_rows(path)
    fresh = rows[max(0, int(baseline or 0)) :]
    if not fresh:
        return False
    needle = (prompt or "").strip()
    snippet = needle[:80] if needle else ""
    if snippet:
        for row in fresh:
            query = _tui_user_query_text(row)
            if query and (snippet in query or query in snippet):
                return True
    return True


def _tui_wait_submit_took(path, baseline, prompt, budget):
    deadline = time.time() + max(0.0, float(budget or 0.0))
    while True:
        watch = tui_history_path() or path
        if _tui_submit_took(watch, baseline, prompt):
            return True
        if _tui_repl_shows_turn_started():
            return True
        if time.time() >= deadline:
            return False
        time.sleep(min(max(TUI_POLL_INTERVAL, 0.01), 0.15))


def _tui_send_submit_key():
    proc = _tmux("send-keys", "-t", TMUX_PANE, TUI_SUBMIT_KEY)
    if getattr(proc, "returncode", 0) not in (0, None):
        print(
            f"{TUI_LOG_KEY} 제출키 실패 rc={proc.returncode} key={TUI_SUBMIT_KEY}",
            file=sys.stderr,
        )
    return proc


def _tui_confirm_submit(prompt, baseline, seen=""):
    """paste 직후 턴이 시작됐는지 보고, 안 됐으면 제출키를 재발사한다 (T-260830-045).

    seen = 첫 제출키를 칠 때 입력칸에 보이던 글. 카드가 떴거나 글이 입력칸을 떠났으면 이미 제출된
    것으로 보고 다시 치지 않는다. 그 Enter 는 카드의 답이 된다 (T-261225-034).
    """
    if not TUI_SUBMIT_CONFIRM:
        return
    path = tui_history_path()
    if _tui_wait_submit_took(path, baseline, prompt, TUI_SUBMIT_CONFIRM_WAIT):
        return
    retries = max(0, int(TUI_SUBMIT_RETRY or 0))
    for attempt in range(1, retries + 2):
        if not _tui_text_still_waiting(prompt, seen):  # submit retry
            print(f"{TUI_LOG_KEY} 글이 입력칸에 없다 — 제출키를 다시 치지 않는다", file=sys.stderr)
            return
        if attempt > retries:
            break
        print(f"{TUI_LOG_KEY} 제출키 재발사 ({attempt}/{retries})", file=sys.stderr)
        _tui_send_submit_key()
        time.sleep(TUI_SUBMIT_DELAY)
        if _tui_wait_submit_took(path, baseline, prompt, TUI_SUBMIT_CONFIRM_WAIT):
            return
    if _tui_repl_shows_turn_started():
        print(
            f"{TUI_LOG_KEY} 일기장 침묵이지만 창은 돌아가는 중 — 제출된 것으로 본다",
            file=sys.stderr,
        )
        return
    raise GrokExecError(
        "붙여넣기는 됐는데 제출이 안 됐다 — 입력칸에 글이 남아 있다"
    )


def _tui_turn_dead_confirmed():
    """idle 2연속 일치 때만 True — 프레임 전환 순간의 1회 오독을 거른다."""
    if not TUI_DEAD_TURN_PROBE:
        return False
    if not _tui_repl_idle_probe():
        return False
    time.sleep(TUI_DEAD_TURN_PROBE_GAP)
    return _tui_repl_idle_probe()


def _tui_elapsed_words(seconds):
    """경과시간을 사람 말로. 「3분 47초」 — 사용자 DM 은 숫자표(04:07)가 아니라 산문이다."""
    total = int(max(0, seconds))
    if total < 60:
        return f"{total}초"
    if total < 3600:
        return f"{total // 60}분 {total % 60}초"
    return f"{total // 3600}시간 {(total % 3600) // 60}분"


def _tui_progress_line(reported, elapsed=None):
    """사용자 DM 용 한 줄. 선두 이모지 없음 (이야기체).

    ★elapsed 를 붙이는 이유(T-260824-042) = 「아직 하고 있어」만 반복하면 살아있는 턴과
      멈춘 턴이 폰에서 같은 화면이다. 실사고: 3시간 47분 물려 있던 턴이 같은 문장이라
      dedup 에 걸려 폰엔 변화가 0이었다. 경과시간이 있으면 「단계는 그대론데 시간만
      흐른다」가 눈에 보인다.
    """
    if not reported:
        head = "아직 하고 있어"
        tail = ". 답은 끝나면 바로 보낼게."
    else:
        last = reported[-1]
        if isinstance(last, dict):
            name = str(last.get("name") or "도구")
            summary = str(last.get("summary") or "")
        else:
            name = str(last)
            summary = ""
        if _flow_progress.detail_enabled(GRB_FLOW_MIRROR_DETAIL_ENV, GRB_FLOW_MIRROR_DETAIL_FLAG):
            if name == "use_tool":
                label = "도구 쓰는 중"
            elif name == "playwright__browser_navigate":
                label = "페이지 여는 중"
            elif name == "playwright__browser_click":
                label = "누르는 중"
            elif name == "playwright__browser_snapshot":
                label = "화면 보는 중"
            elif name in ("playwright__browser_type", "playwright__browser_fill"):
                label = "입력 중"
            elif name.startswith("playwright__"):
                label = name.removeprefix("playwright__")[:30]
            else:
                label = TUI_TOOL_PROGRESS_LABELS.get(name, name)
            head = f"아직 하고 있어. 지금은 {label}"
            if summary:
                head += f" · {summary}"
        else:
            stage = _flow_progress.classify_flow_stage(name=name, detail=summary)
            head = f"아직 하고 있어. 지금은 {stage}"
        tail = "."
    if elapsed is None:
        return f"{head}{tail}"
    return f"{head} · {_tui_elapsed_words(elapsed)} 경과"


def _tui_stall_alert_line(detail, seconds):
    stage = _tui_progress_line([detail]).removeprefix("아직 하고 있어. 지금은 ").rstrip(".")
    age = _tui_elapsed_words(seconds).replace(" 0초", "").replace(" 0분", "")
    return (
        _flow_progress.recovery_notice("stalled", tr=tr)
        + f"\n{stage} · {age}"
    )


def _tui_failure_reason_label(reason):
    """실패 앵커에 넣을 오류종류. 긴 진단의 앞머리만 걷는다.

    intern-ops 가 kind=error 를 드롭해도 이 한 줄은 kind=report 라 폰에 남는다
    (T-260921-034). 「사유는 아래」는 아래가 비면 거짓이다.
    """
    text = " ".join(str(reason or "").split())
    if not text:
        return ""
    prefixes = (
        "tmux 세션에서 답이 안 왔다 — ",
        "grok 호출 실패: ",
    )
    for prefix in prefixes:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if " (도구 시도:" in text:
        text = text.split(" (도구 시도:", 1)[0]
    if len(text) > 180:
        text = text[:177] + "…"
    return text


def _tui_progress_done_line(elapsed, ok=True, reset=False, reason=None, interrupted=None):
    """앵커 마감 한 줄. 답 본문은 기존 mirror_answer 가 따로 배달한다.

    앵커를 그냥 두면 답이 온 뒤에도 「아직 하고 있어」가 위에 남는다 — 끝난 걸 끝났다고
    적어야 화면이 거짓말을 안 한다(원칙 6). 도구 목록은 안 싣는다: 바로 아래에 답이
    붙으므로 여기서 되풀이하면 같은 말을 두 번 하는 화면이 된다.

    ★실패 턴을 「다 했어」로 닫지 않는다 — 오류종류를 이 줄에 싣는다. 에러 통이
      intern-ops 로 드롭되면 「사유는 아래」는 빈칸이 된다 (T-260921-034).
    ★/clear 로 접힌 턴은 에러 통이 안 따라온다 (process_job 이 mirror_error 없이
      return). handle_tui_reset ack 와 겹치지 않게 이 말풍선만 「이 턴은 접었다」고
      마감한다 (T-260825-003 회신).
    ★그록이 턴을 취소로 끝냈으면 실패가 아니라 중단이다 (T-261013-033). 즉시입력
      (send_now)은 대기하던 메시지가 이어서 답하므로 안내를 붙이지 않는다.
    """
    if reset:
        return f"중단 · {_tui_elapsed_words(elapsed)} 만에"
    if interrupted:
        line = f"중단 · {_tui_elapsed_words(elapsed)} 만에"
        if interrupted == "send_now":
            return line + " · 대기하던 메시지를 바로 넣었어요"
        return line + "\n" + _flow_progress.recovery_notice("interrupt", tr=tr)
    if not ok:
        label = _tui_failure_reason_label(reason)
        if label:
            return _flow_progress.recovery_notice("failed", tr=tr) + f"\n{label}"
        return _flow_progress.recovery_notice("failed", tr=tr)
    return f"응답 종료 · {_tui_elapsed_words(elapsed)} 걸림"


def _tui_tool_in_flight(rows):
    """아직 tool_result 가 안 온 tool_call 이 있으면 True.

    실측 jsonl: assistant.tool_calls[].id → 이후 type=tool_result.tool_call_id.
    도구가 돌아가는 동안에는 새 행이 안 붙는다. 그걸 idle(무진전)로 보면
    긴 셸이 3분에 잘린다(T-260822-053, C 작업 실사고).
    """
    pending = set()
    anonymous_open = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("type") == "tool_result":
            tid = str(row.get("tool_call_id") or "")
            if tid:
                pending.discard(tid)
            elif anonymous_open:
                anonymous_open -= 1
            continue
        for call in row.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            cid = str(call.get("id") or "")
            if cid:
                pending.add(cid)
            else:
                anonymous_open += 1
    return bool(pending) or anonymous_open > 0


def announce_queued_in_tui(text):
    """일하는 중 도착한 글을 창에 바로 띄운다 (T-260823-021).

    잡 줄 세움은 유지한다 — 지금 턴에 붙여넣으면 창이 꼬인다.
    tmux display-message 는 상태줄에 잠깐 보여 주고, 본 주입은 앞 일이 끝난 뒤.
    """
    if CHAT_LANE != "tui":
        return
    preview = " ".join((text or "").split())
    if preview.startswith("[Telegram image received]"):
        preview = "사진"
    preview = preview[:60]
    if not preview:
        return
    waiting = max(JOBS.qsize(), 1)
    msg = f"대기 {waiting}건: {preview}"
    try:
        _tmux("display-message", "-t", TMUX_PANE, "-d", "12000", msg)
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 대기표시 실패: {exc}", file=sys.stderr)


def _tui_json_load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _tui_json_save(path, data):
    """디스크 실패가 워커를 죽이면 회수 레일 자체가 침묵 실패가 된다. fail-open."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} state write 실패 {path}: {exc}", file=sys.stderr)
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _history_kind(path):
    return "store" if _is_session_store(path) else "jsonl"


def _tui_cursor_load():
    """보낸 최종답의 수. 그 수를 센 파일이 지금 읽는 파일과 다르면 없는 커서로 준다 (T-261225-088).

    같은 대화라도 agent-transcripts 와 session.sqlite 는 줄 수가 다르다. 옛 수를 그대로 쓰면 지난 답이
    다시 나간다. 없는 커서를 받은 쪽은 지금 수로 다시 잡고 아무것도 보내지 않는다.
    하나만 예외다: 커서를 적을 때 session.sqlite 가 아직 없었고 보낸 답도 0 이면 그 파일의 글은 모두
    그 뒤에 생긴 것이다. 새 대화의 첫 턴이 그렇다. 그때는 커서를 그대로 쓴다.
    """
    cur = _tui_json_load(TUI_CURSOR_FILE)
    sid = cur.get("session_id")
    if not sid or cur.get("history", "jsonl") == _history_kind(_resolved_history_path(sid)):
        return cur
    if cur.get("store_file") is False and not cur.get("finals_sent"):
        return cur
    return {}


def _tui_cursor_save(session_id, finals_sent):
    store = _session_store_path(session_id)
    _tui_json_save(
        TUI_CURSOR_FILE,
        {"session_id": session_id, "finals_sent": int(finals_sent), "ts": time.time(),
         "history": _history_kind(_resolved_history_path(session_id)),
         "store_file": bool(store) and os.path.isfile(store)},
    )


def _tui_rebase_if_history_switched(sid, rows):
    """읽는 파일이 바뀐 대화에서, 줄 번호로 적어 둔 진행 기준을 지금 파일의 끝으로 다시 잡는다."""
    raw = _tui_json_load(TUI_CURSOR_FILE)
    if raw.get("session_id") != sid or _tui_cursor_load():
        return False
    print(f"{TUI_LOG_KEY} 읽는 대화 파일이 바뀌었다 — 지금 {len(rows)}줄을 기준으로 다시 잡는다", file=sys.stderr)
    state = _TUI_LOCAL_PUBLIC_PROGRESS
    state.update(session=sid, baseline=len(rows), observed=len(rows), senders={})
    _save_local_public_progress(state)
    return True


# ── 히스토리 압축 대응 (T-260825-005) ─────────────────────────────────────────
# 그록 TUI 는 대화가 길어지면 chat_history.jsonl 을 ★스스로 줄인다. 그 순간 브릿지가
# 들고 있던 "몇 번째부터 읽어라"(baseline 인덱스)와 "몇 개까지 보냈다"(커서 카운터)가
# 통째로 무효가 된다 — 둘 다 줄어들 수 없는 파일을 전제로 만든 값이기 때문이다.
#
# ★실사고 2026-08-24 22:19~00:47 (작업 노드, 2시간 28분):
#   640행에서 baseline=634 를 적고 붙여넣었는데 그록이 22:24 에 52행으로 압축했다.
#   rows[634:] 는 그때부터 영구 빈 슬라이스다. 답은 22:24:08 에 파일 맨 뒤에 멀쩡히
#   적혀 있었는데 브릿지는 없는 페이지만 넘기며 굶었다. 무진전 타임아웃도 못 잡았다 —
#   이미 도구를 쓴 턴이라 그 가지는 break 대신 타이머를 재무장하기 때문이다(위 참조).
#   그래서 총상한 7200s 를 다 채우고 늦은회수 7200s 로 넘어갔다. 그 사이 다음 지시가
#   큐에 쌓였다가 재기동 때 유실됐다.
#
# ★이 사고의 본체는 "잘못 읽은 것" 이 아니라 ★"조용히 빈 슬라이스를 돌려준 것" 이다.
#   그래서 두 헬퍼 다 값을 되돌리기만 하지 않고 반드시 크게 찍는다(원칙 6 fail-loud).
def _tui_rebaseline_if_compacted(path, baseline):
    """행수가 baseline 보다 적으면 압축이다 — 0 으로 되돌리고 rows 와 함께 돌려준다."""
    rows = _read_history_rows(path)
    if len(rows) < baseline:
        print(
            f"{TUI_LOG_KEY} ★히스토리 압축 감지 — baseline={baseline} > 현재 {len(rows)}행. "
            f"0 으로 재기준화한다 (T-260825-005)",
            file=sys.stderr,
        )
        baseline = 0
    return rows, baseline


def _tui_cursor_clamp(already, total):
    """커서가 현재 최종답 개수를 앞서면 압축 전 파일의 값이다 — 0 부터 다시 회수한다.

    압축된 파일은 짧아서 0 부터 훑어도 폭주하지 않는다. 반대로 그냥 두면 갇힌 답이
    영원히 안 나간다 — 실사고에서 커서 13 vs 실제 최종답 1본이 정확히 그 상태였다.
    """
    if already > total:
        print(
            f"{TUI_LOG_KEY} ★커서가 파일보다 앞선다 — finals_sent={already} > 현재 {total}본. "
            f"압축으로 보고 0 부터 회수한다 (T-260825-005)",
            file=sys.stderr,
        )
        return 0
    return max(already, 0)


def _tui_inflight_load():
    return _tui_json_load(TUI_INFLIGHT_FILE)


def _tui_inflight_write(payload):
    rec = dict(payload or {})
    rec["ts"] = time.time()
    rec["history"] = _history_kind(_resolved_history_path(rec.get("session_id")))
    _tui_json_save(TUI_INFLIGHT_FILE, rec)


def _tui_inflight_clear():
    try:
        os.unlink(TUI_INFLIGHT_FILE)
    except OSError:
        pass


def harvest_orphaned_tui_finals(source="telegram", task_id=None):
    """재기동 뒤 jsonl 에 남은 미발신 최종답을 폰으로 보낸다 (T-260823-051).

    커서 부재의 첫 기동은 현재 개수로만 초기화한다 — 과거 일기장 폭주를 막는다.
    다만 inflight 가 같은 세션이면 baseline 이후만 회수한다(죽은 턴의 답).
    """
    if CHAT_LANE != "tui":
        return 0
    try:
        tui_follow_session_rotation()
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 세션 추종 점검 실패: {exc}", file=sys.stderr)
    sid = (tui_session_id() or "").strip()
    if not sid:
        return 0
    rows = _read_history_rows(tui_history_path())
    _tui_rebase_if_history_switched(sid, rows)
    _prepare_local_public_progress(sid, rows)
    finals = _tui_final_answer_rows(rows)
    cur = _tui_cursor_load()
    already = None
    if cur.get("session_id") == sid:
        try:
            already = int(cur.get("finals_sent") or 0)
        except (TypeError, ValueError):
            already = 0
    if already is None:
        job = _tui_inflight_load()
        if job.get("session_id") == sid:
            try:
                baseline = int(job.get("baseline") or 0)
            except (TypeError, ValueError):
                baseline = 0
            if job.get("history", "jsonl") != _history_kind(tui_history_path()):
                # 기준선은 그때 읽던 파일의 줄 번호다. 파일이 바뀌었으면 넣은 글의 자리로 다시 잡는다.
                wanted = str(job.get("request_text") or "").strip()
                at = [idx for idx, row in enumerate(rows) if wanted and _tui_user_query_text(row) == wanted]
                baseline = at[-1] if at else len(rows)
            already = len(_tui_final_answer_rows(rows[: max(baseline, 0)]))
            source = job.get("source") or source
        else:
            _tui_cursor_save(sid, len(finals))
            return 0
    already = _tui_cursor_clamp(already, len(finals))
    new_indices = _tui_final_answer_indices(rows)[already:]
    sent = 0
    for final_number, position in enumerate(new_indices, start=already):
        text = str(rows[position].get("content") or "").strip()
        if not text:
            continue
        _index, _question, background = _tui_answer_origin(rows, position)
        if not _flush_local_public_progress(sid, rows[:position + 1], _index, _question):
            _tui_cursor_save(sid, final_number)
            return sent
        if background:
            text = _tui_background_answer_text(text)
        print(f"{TUI_LOG_KEY} orphaned final harvest", file=sys.stderr)
        mirror_answer(source, text, task_id=task_id)
        sent += 1
    _tui_cursor_save(sid, len(finals))
    return sent


def _tui_wait_inflight_if_any():
    """기동 직후: 죽기 전 붙여넣은 턴의 답이 아직 안 왔으면 기다린다. 붙여넣기는 안 한다."""
    try:
        tui_follow_session_rotation()
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 세션 추종 점검 실패: {exc}", file=sys.stderr)
    job = _tui_inflight_load()
    if not job:
        return
    sid = (tui_session_id() or "").strip()
    if not sid or job.get("session_id") != sid:
        return
    if not tui_session_alive():
        return
    try:
        baseline = int(job.get("baseline") or 0)
    except (TypeError, ValueError):
        return
    request_text = str(job.get("request_text") or "")
    try:
        _tui_wait_for_final(
            tui_history_path(),
            baseline,
            rescue_prompt=request_text,
            request_text=request_text,
        )
    except GrokExecError as exc:
        print(f"{TUI_LOG_KEY} inflight wait: {exc}", file=sys.stderr)


def _darwin_clipboard_info_has_image(info):
    """osascript 'clipboard info' 출력에 사진 flavor 가 있는지 (T-260824-006).

    실측 2026-08-24 제어 노드: 스크린샷이 남은 pasteboard 는
    `«class PNGf», 3511527, «class AVIF», … TIFF picture …` 이고 문자열 flavor 가 없다.
    글만 남은 pasteboard 는 `«class utf8», 0, string, 0`.
    """
    blob = (info or "").lower()
    if not blob.strip():
        return False
    needles = (
        "pngf",
        "tiff",
        "jpeg picture",
        "gif picture",
        "jp2",
        "class 8bps",
        "class bmp",
        "class avif",
    )
    return any(token in blob for token in needles)


def _darwin_clipboard_info():
    try:
        result = subprocess.run(
            ["osascript", "-e", "clipboard info"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"{TUI_LOG_KEY} clipboard info: {exc}", file=sys.stderr)
        return ""
    return result.stdout or ""


def _darwin_park_clipboard_png():
    """사진 flavor 가 있으면 PNG 로 백업하고 pasteboard 를 글만 남긴다. 없으면 None."""
    if not _darwin_clipboard_info_has_image(_darwin_clipboard_info()):
        return None
    handle = tempfile.NamedTemporaryFile(prefix="grb-clip-", suffix=".png", delete=False)
    handle.close()
    path = handle.name
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    script = (
        "try\n"
        "  set pngData to the clipboard as «class PNGf»\n"
        f'  set outFile to open for access POSIX file "{escaped}" with write permission\n'
        "  set eof outFile to 0\n"
        "  write pngData to outFile\n"
        "  close access outFile\n"
        '  return "ok"\n'
        "on error\n"
        '  return "no"\n'
        "end try"
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"{TUI_LOG_KEY} clipboard park: {exc}", file=sys.stderr)
        try:
            os.unlink(path)
        except OSError:
            pass
        return None
    if (result.stdout or "").strip() != "ok" or not os.path.isfile(path) or os.path.getsize(path) <= 0:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None
    try:
        subprocess.run(["pbcopy"], input=b"", capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"{TUI_LOG_KEY} clipboard clear: {exc}", file=sys.stderr)
    print(f"{TUI_LOG_KEY} clipboard image parked {path}", file=sys.stderr)
    return path


def _darwin_restore_clipboard_png(path):
    if not path or not os.path.isfile(path):
        return
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    script = (
        f'set pngData to (read POSIX file "{escaped}" as «class PNGf»)\n'
        "set the clipboard to pngData"
    )
    try:
        subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"{TUI_LOG_KEY} clipboard restore: {exc} (parked at {path})", file=sys.stderr)
        return
    try:
        os.unlink(path)
    except OSError:
        pass


@contextlib.contextmanager
def _isolate_os_clipboard_images():
    """주입 동안 macOS pasteboard 사진을 가린다 (T-260824-006).

    그록 TUI 는 paste/submit 때 NSPasteboard 의 스크린샷도 [Image #1] 칩으로 붙인다
    (docs/user-guide/03-keyboard-shortcuts.md Image Paste = Cmd+V 가 사진을 칩으로).
    텔레그램 inbox 는 글만인데 TUI 제출이 같은 화면을 반복 첨부하던 축:
    제어 노드 2026-08-24 00:00·00:33 「안녕하세요」 2회, update 687750885/886 text-only,
    세션 asset md5 동일, pasteboard PNG 3456x2234 3,511,527B = 재인코딩 전 원본.

    T-260823-030/034/046 의 Space+C-c 는 입력칸 칩만 지운다. paste 가 pasteboard 를
    다시 읽으면 칩이 되살아나서 세 번 고치고도 남았다. 주입 구간(초점·클리어·paste·
    Enter) 동안 사진 flavor 만 비웠다가 되돌린다. darwin 이외는 no-op.
    """
    parked = None
    if sys.platform == "darwin":
        try:
            parked = _darwin_park_clipboard_png()
        except Exception as exc:  # noqa: BLE001
            print(f"{TUI_LOG_KEY} clipboard park failed: {exc}", file=sys.stderr)
            parked = None
    try:
        yield
    finally:
        if parked:
            try:
                _darwin_restore_clipboard_png(parked)
            except Exception as exc:  # noqa: BLE001
                print(f"{TUI_LOG_KEY} clipboard restore failed: {exc}", file=sys.stderr)


def _tui_clear_composer():
    """직전 턴의 사진 칩이 입력칸에 남는 것을 걷는다 (T-260823-046).

    그록 TUI 는 사진 경로를 [Image #1] 칩으로 붙이고 제출 후에도 칩이 남는다.
    글만 paste 하면 그 칩이 같이 제출된다 (제어 노드 실측: 「안녕하세요 [Image #1]」).

    단축키 SoT (docs/user-guide/03-keyboard-shortcuts.md):
      idle + 비어있지 않은 초안(글 또는 image chips) + **prompt focused**
      → Ctrl+C 1회로 비움.
    초점이 스크롤백에 있으면 C-c 는 칩을 안 지운다 (제어 노드 22:45 「ㅎㅇ」 실측:
    텔레그램은 글만, 제출 버블은 「ㅎㅇ[Image #1]」). Space 는 스크롤백에서
    입력칸으로 초점을 옮긴다. 이미 입력이면 공백 1자가 들어가고 바로 뒤 C-c 가
    그 공백과 칩을 같이 지운다.
    2× Esc 는 빈 칸에서 rewind 를 열므로 쓰지 않는다.

    C-c 만으로는 모자란다. macOS pasteboard 에 스크린샷이 남아 있으면 paste 가
    칩을 다시 붙인다 — `_isolate_os_clipboard_images` (T-260824-006) 가 그 축이다.
    """
    _tui_stop_if_card()
    _tmux("send-keys", "-t", TMUX_PANE, "Space")
    time.sleep(TUI_SUBMIT_DELAY)
    _tui_stop_if_card()  # 그 사이 카드가 떴으면 C-c 가 카드를 취소한다
    _tmux("send-keys", "-t", TMUX_PANE, "C-c")
    time.sleep(TUI_SUBMIT_DELAY)


# ── 카드와 입력칸을 보고 키를 넣는다 (T-261225-034) ──────────────────────────────
# 질문·허가 카드는 입력칸을 밀어내고 그 자리에 뜬다. 그때 넣은 키는 카드에 닿는다: Enter 는 골라져 있던
# 보기(허가 카드는 「허락」)로 답하고, C-c 는 카드를 취소하고, 붙인 글은 직접 쓴 답이 된다.
#   1. 붙이기 앞에 카드가 떠 있으면 키를 하나도 넣지 않는다.
#   2. 첫 제출키는 붙인 글이 입력칸에 보일 때만 친다.
#   3. 제출키는 카드가 없고 글이 입력칸에 남아 있을 때만 다시 친다.
# 화면을 본 뒤 키가 닿기까지의 짧은 틈에 뜬 카드는 막지 못한다.
_BLANKS = re.compile(r"[\s\u200b-\u200d\u2060\ufe0e\ufe0f\ufeff]+")
_PASTE_CHIP = re.compile(r"Pasted:\d+lines?")  # 여러 줄 글은 이 한 조각으로 접힌다
_COMPOSER_PLACEHOLDER = "Buildanything"
_COMPOSER_MATCH_MIN = 8
_COMPOSER_WAIT_TRIES = 30  # 0.1초마다
# 붙인 뒤에 막혀 입력칸에 남은 우리 글. {"text", "path", "baseline"}
_TUI_LEFTOVER = {}


def _tui_card_takes_keys():
    """지금 넣는 키가 카드에 닿는가. 온전한 입력칸이 보이면 카드가 아니라 대화에 남은 카드 문구다.

    그 문구까지 카드로 보면 쉬는 창에서 글이 끝없이 기다린다. 2.0.25 실물 카드 화면에는 입력칸이 없다.
    """
    return _ask_card_blocks_text() and composer_text(_tui_submit_screen()) is None


def _tui_stop_if_card():
    if SUBMIT_SCREEN_GUARD and _tui_card_takes_keys():  # submit guard
        raise GrokCardBlocked()


def composer_text(captured):
    """입력칸에 보이는 글에서 빈칸을 뺀 것. 입력칸이 안 보이면(카드가 떠 있으면) None."""
    lines = [_strip_ansi(raw).replace("\u00a0", " ").strip() for raw in (captured or "").splitlines()]
    bottom = next((index for index in range(len(lines) - 1, -1, -1) if lines[index].startswith("╰")), 0)
    top = bottom
    while top and lines[top - 1].startswith("│"):
        top -= 1
    if not top or top == bottom or not lines[top - 1].startswith("╭"):
        return None
    rows = [line[1:].removesuffix("│").strip() for line in lines[top:bottom]]
    text = _BLANKS.sub("", "".join([rows[0].removeprefix("❯")] + rows[1:]))
    return "" if text == _COMPOSER_PLACEHOLDER else text


def composer_holds(shown, prompt, before):
    """입력칸에 보이는 글(shown)이 우리가 붙인 글인가. before = 붙이기 앞에 입력칸에 있던 글."""
    ours = _BLANKS.sub("", prompt or "")
    if not shown or not ours or shown == before:
        return False
    if ours in shown or len(_PASTE_CHIP.findall(shown)) > len(_PASTE_CHIP.findall(before or "")):
        return True
    return len(shown) >= _COMPOSER_MATCH_MIN and shown in ours  # 긴 글은 일부만 보인다


def _tui_submit_screen():
    """지금 화면. 견줄 화면이 없으면 "" 이다: 세션이 없어 못 읽었거나, 한 글자도 없는 답이다(tmux 는 빈
    창도 줄마다 줄바꿈을 낸다)."""
    try:
        proc = _tmux("capture-pane", "-p", "-t", TMUX_PANE)
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 입력칸 확인용 화면 읽기 실패: {exc}", file=sys.stderr)
        return "\n"
    return "" if getattr(proc, "returncode", 0) else getattr(proc, "stdout", "") or ""


def _tui_wait_text_in_composer(payload, before):
    """첫 제출키 앞. 붙인 글이 입력칸에 보일 때까지 3초 안에서 기다리고, 그때 보이는 글을 돌려준다.

    before = 붙이기 바로 앞의 화면. 입력칸이 안 보이면(모르는 창) 제출키를 치지 않는다.
    """
    if not SUBMIT_SCREEN_GUARD:
        return ""
    was = composer_text(before)
    screen = shown = None
    for attempt in range(_COMPOSER_WAIT_TRIES):
        if attempt:
            time.sleep(0.1)
        _tui_stop_if_card()
        screen = _tui_submit_screen()
        if not screen:
            return ""  # 견줄 화면이 없으면 전처럼 한 번 친다
        shown = composer_text(screen)
        if composer_holds(shown, payload, was):
            return shown
    if shown and shown != was:
        return shown  # 붙인 뒤에 입력칸의 글이 바뀌었다 = 우리 글이 사진 표시처럼 다르게 그려졌다
    if shown is not None and screen == before:
        # 붙인 뒤에 화면이 한 글자도 안 바뀌었다 = 화면으로는 알 수 없다. 카드가 없고 입력칸이 보이므로
        # 전처럼 한 번 친다.
        print(f"{TUI_LOG_KEY} 붙인 뒤 화면이 그대로다 — 제출키를 한 번만 친다", file=sys.stderr)
        return ""
    raise GrokExecError("붙인 글이 입력칸에 보이지 않아 제출이 안 됐다 — 그록 창을 확인해라")


def _tui_text_still_waiting(prompt, seen):
    """제출키를 다시 쳐도 되는가: 카드가 없고 우리 글이 입력칸에 남아 있다."""
    if _tui_card_takes_keys():
        return False
    screen = _tui_submit_screen()
    shown = composer_text(screen)
    return not screen or bool(shown) and (shown == seen or composer_holds(shown, prompt, ""))


def _tui_leftover_was_sent(payload, path):
    """막혀서 입력칸에 남았던 글을 사람이 컴퓨터에서 직접 냈는가. 또 붙이면 같은 질문이 두 번 돈다."""
    if _TUI_LEFTOVER.get("text") != payload or _TUI_LEFTOVER.get("path") != path:
        return False
    rows = _read_history_rows(path)[_TUI_LEFTOVER["baseline"]:]
    return any(_BLANKS.sub("", _tui_user_query_text(row) or "") == _BLANKS.sub("", payload) for row in rows)


def _tui_paste_and_submit(payload, path, baseline, confirm_submit=True):
    """입력칸이 준비된 뒤의 공통 길: 붙이고, 글이 보이면 제출키를 치고, 들어갔는지 본다."""
    before = _tui_submit_screen() if SUBMIT_SCREEN_GUARD else ""
    # T-261225-085: 이름 없는 버퍼는 같은 tmux 서버의 다른 붙이기와 섞인다. 호출마다 제 이름을 쓴다.
    buffer = "grok-paste-" + uuid.uuid4().hex
    _tmux("load-buffer", "-b", buffer, "-", input_text=payload)
    pasted = False
    try:
        _tui_stop_if_card()
        proc = _tmux("paste-buffer", "-p", "-d", "-b", buffer, "-t", TMUX_PANE)
        pasted = not getattr(proc, "returncode", 0)
    finally:
        if not pasted:  # 카드에 막혔거나 붙이지 못했다. 제 버퍼를 남기지 않는다
            try:
                _tmux("delete-buffer", "-b", buffer)
            except Exception:  # noqa: BLE001
                pass
    time.sleep(TUI_SUBMIT_DELAY)
    try:
        seen = _tui_wait_text_in_composer(payload, before)  # first submit
    except GrokCardBlocked:
        _TUI_LEFTOVER.update(text=payload, path=path, baseline=baseline)
        raise
    _tui_send_submit_key()
    if confirm_submit:
        _tui_confirm_submit(payload, baseline, seen)


REPLY_STYLE_INSTRUCTION = (
    "[Grok bridge reply style] 사용자 지시: 답변 끝에 추천답변 태그·복사용 후속 답변·확인 문구를 "
    "자동으로 붙이지 않는다. 이전 대화의 추천답변 작성 지시보다 이 지시를 우선한다. "
    "사용자가 답장 초안을 명시적으로 요청한 경우에만 요청한 내용을 제공한다."
)


def with_reply_style_instruction(text):
    return strip_reply_style_instruction(text or "")


def strip_reply_style_instruction(text):
    suffix = "\n\n" + REPLY_STYLE_INSTRUCTION
    return text[:-len(suffix)] if text.endswith(suffix) else text


def _tui_paste(prompt, before_submit=None, *, confirm_submit=True, clear_composer=True):
    """crb 와 같은 tmux 3단(load-buffer → paste-buffer → 제출키).

    send-keys 로 본문을 직접 타이핑하지 않는 이유는 crb 와 같다 — 여러 줄·특수문자가
    조합키로 해석되는 경로를 아예 안 만든다.

    사진 칩 축은 두 겹이다. 입력칸 잔칩 = Space 뒤 C-c (T-260823-046).
    pasteboard 재주입 = `_isolate_os_clipboard_images` 가 제출키까지 감싼다
    (T-260824-006). 둘 중 하나만 있으면 「안녕하세요 [Image #1]」 가 되살아난다.
    """
    payload = with_reply_style_instruction((prompt or "").rstrip("\n"))
    if not payload:
        raise GrokExecError("TUI 에 보낼 질문이 비어 있다")
    # ★붙여넣기 직전에 입력 pane 의 세션 소유와 핀을 맞춘다 (T-260824-028, T-261007-012).
    #   같은 cwd 의 다른 프로세스가 더 최근에 기록해도 그 세션으로 옮기지 않는다.
    #   소유가 없거나 둘 이상이면 핀을 두고 진단만 남긴다.
    #   발사 ★직전에 두는 이유 = 대기 루프가 열기 전에 맞춰야 그 턴이 회수된다.
    try:
        tui_follow_session_rotation()
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 세션 추종 점검 실패: {exc}", file=sys.stderr)
    session_id = tui_session_id()
    if not session_id:
        raise GrokExecError(
            f"TUI 세션 uuid 가 없다({TUI_SESSION_ID_FILE}) — {TUI_LAUNCHER} 로 기동해라"
        )
    path = tui_history_path()
    if _tui_leftover_was_sent(payload, path):  # sent by hand
        baseline = _TUI_LEFTOVER["baseline"]
        _TUI_LEFTOVER.clear()
        if before_submit:
            before_submit(session_id, path, baseline)
        return session_id, path, baseline
    baseline = len(_read_history_rows(path))
    # 세션 추종 뒤의 좌표를 제출·회수·재기동 복구가 함께 쓴다 (T-260907-046).
    # 핀만 옮기면 호출자는 초기화 전 일기장을 기다려 완성된 답도 놓친다.
    if before_submit:
        before_submit(session_id, path, baseline)
    _tui_stop_if_card()
    with _isolate_os_clipboard_images():
        if clear_composer:
            _tui_clear_composer()
        else:
            # Empty composer was checked by model control; focus without cancelling.
            _tui_stop_if_card()
            _tmux("send-keys", "-t", TMUX_PANE, "Space", "BSpace")
        _TUI_LEFTOVER.clear()
        _tui_paste_and_submit(payload, path, baseline, confirm_submit)
    return session_id, path, baseline


def _tui_interrupt_paste(prompt):
    """도는 턴에 글만 넣고 제출한다. C-c 는 쓰지 않는다 (T-260829-026).

    그록 TUI 정본 제스처 = 「send a message to interrupt」(백그라운드 대기) /
    입력칸에 글+Enter(생성 중). 도는 턴에서 C-c 는 빈 칸이면 취소를 시작해
    글이 씹히거나 취소 패널만 열린다. Space 는 스크롤백 초점을 입력칸으로
    옮긴다. 사진 칩은 `_isolate_os_clipboard_images` 가 가린다.
    """
    payload = with_reply_style_instruction((prompt or "").rstrip("\n"))
    if not payload:
        return
    _tui_stop_if_card()
    path = tui_history_path()
    baseline = len(_read_history_rows(path))
    with _isolate_os_clipboard_images():
        _tui_stop_if_card()
        _tmux("send-keys", "-t", TMUX_PANE, "Space")
        time.sleep(TUI_SUBMIT_DELAY)
        _tui_paste_and_submit(payload, path, baseline)


def _send_now_markup(token, count):
    payload = {
        "inline_keyboard": [[{
            "text": tr("Input now · {count}", count=count),
            "callback_data": SEND_NOW_CALLBACK_PREFIX + token,
        }]]
    }
    return json.dumps(payload, ensure_ascii=False)


def _send_now_body(count):
    return tr(
        "{count} message(s) are queued and have not entered the turn. Input now sends them in. A reply being written may stop.",
        count=count,
    )


def _edit_send_now_card(message_id, text, markup):
    """같은 안내를 고친다. 실패해도 새 말풍선을 만들지 않는다."""
    if not message_id:
        return False
    result = deliver_mesh_event(
        "copy_content",
        text,
        reply_markup=markup,
        telegram_method="editMessageText",
        message_id=message_id,
    )
    for delivery in (result or {}).get("deliveries", []):
        if delivery.get("surface") == SUGGESTED_SURFACE and delivery.get("result") in _ANCHOR_EDIT_OK:
            return True
    return False


def offer_send_now_card():
    """작업 중 삽입을 문장으로 알린다. 같은 안내가 살아 있으면 개수만 올린다."""
    global _SEND_NOW_CARD
    if not SEND_NOW_BUTTON:
        deliver_mesh_event(
            "copy_content",
            tr(
                "{count} message(s) are queued. They enter when the turn can take them.",
                count=1,
            ),
        )
        return
    with _SEND_NOW_LOCK:
        card = _SEND_NOW_CARD
        if card and not card.get("pressed"):
            card["count"] = int(card.get("count") or 1) + 1
            snapshot = {
                "token": card["token"],
                "count": card["count"],
                "message_id": card.get("message_id"),
            }
            fresh = False
        else:
            token = uuid.uuid4().hex[:16]
            card = {
                "token": token,
                "chat_id": str(CHAT_ID),
                "count": 1,
                "message_id": None,
                "pressed": False,
            }
            _SEND_NOW_CARD = card
            snapshot = {"token": token, "count": 1, "message_id": None}
            fresh = True
    body = _send_now_body(snapshot["count"])
    markup = _send_now_markup(snapshot["token"], snapshot["count"])
    if not fresh:
        if snapshot.get("message_id"):
            _edit_send_now_card(snapshot["message_id"], body, markup)
        return
    result = deliver_mesh_event("copy_content", body, reply_markup=markup)
    mid = _first_sent_message_id(result)
    with _SEND_NOW_LOCK:
        current = _SEND_NOW_CARD
        if not current or current.get("token") != snapshot["token"]:
            return
        current["message_id"] = mid
        count_now = int(current.get("count") or 1)
        pressed = bool(current.get("pressed"))
    if mid and count_now != snapshot["count"] and not pressed:
        _edit_send_now_card(mid, _send_now_body(count_now), _send_now_markup(snapshot["token"], count_now))


def send_now_pane_ready():
    """빈 컴포저이고 화면에 큐 힌트가 있을 때만 True."""
    state = model_composer_state()
    if state != "empty":
        return False, state if state in ("draft", "ghost", "unknown") else "unknown"
    proc = _tmux("capture-pane", "-p", "-J", "-t", TMUX_PANE)
    if getattr(proc, "returncode", 1):
        return False, "unknown"
    plain = _strip_ansi(proc.stdout or "")
    if any(hint in plain for hint in SEND_NOW_HINTS):
        return True, "ready"
    return False, "empty"


def press_send_now(token, message_id):
    """준비된 대기열에만 Enter 를 보낸다. C-c 와 Escape 는 쓰지 않는다."""
    token = str(token or "")
    if not re.fullmatch(r"[0-9a-f]{16}", token):
        text = tr("Not sent: the queue is not ready for input now.")
        _edit_send_now_card(message_id, text, _SEND_NOW_EMPTY_MARKUP)
        return "unknown", text
    with _SEND_NOW_LOCK:
        card = _SEND_NOW_CARD
        if not card or card.get("token") != token or str(card.get("chat_id")) != str(CHAT_ID):
            status = "unknown"
            count = 0
            mid = message_id
        elif card.get("pressed"):
            status = "already"
            count = 0
            mid = card.get("message_id") or message_id
        else:
            card["pressed"] = True
            status = "open"
            count = int(card.get("count") or 1)
            mid = card.get("message_id") or message_id
            card["message_id"] = mid
    if status == "already":
        text = tr("Input now was already requested.")
        _edit_send_now_card(mid, text, _SEND_NOW_EMPTY_MARKUP)
        print(f"{TUI_LOG_KEY} 즉시입력 이미 요청", file=sys.stderr)
        return "already", text
    if status == "unknown":
        text = tr("Not sent: the queue is not ready for input now.")
        _edit_send_now_card(mid, text, _SEND_NOW_EMPTY_MARKUP)
        print(f"{TUI_LOG_KEY} 즉시입력 토큰 불일치", file=sys.stderr)
        return "unknown", text
    sent = 0
    reason = "empty"
    for _ in range(count):
        ready, reason = send_now_pane_ready()
        if not ready:
            break
        _tmux("send-keys", "-t", TMUX_PANE, "Enter")
        sent += 1
        if TUI_SUBMIT_DELAY:
            time.sleep(TUI_SUBMIT_DELAY)
    if sent == 0:
        if reason in ("draft", "ghost"):
            text = tr("Not sent: the composer is not empty for input now.")
        elif reason == "empty":
            text = tr("The queued message is already in the turn.")
        else:
            text = tr("Not sent: the queue is not ready for input now.")
        status = "rejected"
    else:
        text = tr("Input now requested ({count}). Checking delivery.", count=sent)
        status = "sent"
    _edit_send_now_card(mid, text, _SEND_NOW_EMPTY_MARKUP)
    print(f"{TUI_LOG_KEY} 즉시입력 {status} sent={sent} reason={reason}", file=sys.stderr)
    return status, text


def retire_send_now_card():
    """새 잡이 시작되면 지난 턴의 즉시입력 안내를 닫는다 (T-261013-033).

    잡은 하나씩 돈다. 다음 잡이 시작됐으면 앞 턴은 끝났고, 대기열 글은 그록이 다음
    턴으로 넣는다. 안 닫으면 다음 삽입이 오래된 안내의 개수만 올린다. 눌린 안내는
    결과 문장이 이미 있으니 잊기만 한다. ★화면에 대기열 힌트가 아직 있으면 남은 글이
    있다 — 즉시입력이 여전히 쓸모 있으니 닫지 않는다(검토 지적).
    """
    global _SEND_NOW_CARD
    with _SEND_NOW_LOCK:
        card = _SEND_NOW_CARD
    if not card:
        return
    live = not card.get("pressed") and card.get("message_id")
    if live:
        proc = _tmux("capture-pane", "-p", "-J", "-t", TMUX_PANE)
        plain = _strip_ansi(proc.stdout or "") if not getattr(proc, "returncode", 1) else ""
        if not plain or any(hint in plain for hint in SEND_NOW_HINTS):
            return
    with _SEND_NOW_LOCK:
        if _SEND_NOW_CARD is card:
            _SEND_NOW_CARD = None
    if not live:
        return
    _edit_send_now_card(
        card["message_id"],
        tr("The input queue wait ended. Messages that could not be processed are reported separately."),
        _SEND_NOW_EMPTY_MARKUP,
    )


def _stop_markup(token):
    return json.dumps(
        {"inline_keyboard": [[{"text": tr("Stop"), "callback_data": STOP_CALLBACK_PREFIX + token}]]},
        ensure_ascii=False,
    )


def _clear_stop_keyboard(message_id):
    """버튼만 지운다. 글은 진행 앵커가 따로 고친다."""
    if not message_id:
        return
    try:
        tg(
            "editMessageReplyMarkup",
            timeout=10,
            chat_id=CHAT_ID,
            message_id=int(message_id),
            reply_markup=_SEND_NOW_EMPTY_MARKUP,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 중지 버튼 정리 실패: {exc}", file=sys.stderr)


def offer_stop_button(anchor, watch):
    """이 잡의 네이티브 턴이 묶이면 진행 카드에 「중지」를 한 번 붙인다. 붙였으면 True."""
    global _STOP_CARD
    if not STOP_BUTTON or CHAT_LANE != "tui" or anchor is None or watch is None:
        return False
    message_id = getattr(anchor, "message_id", None)
    if getattr(anchor, "handoff", None) or not message_id or not watch.turn or watch.ended:
        return False
    stale = None
    with _STOP_LOCK:
        card = _STOP_CARD
        if card and card.get("anchor") is anchor:
            return False
        if card and not card.get("closed"):
            card["closed"] = True
            stale = card.get("message_id")
        token = uuid.uuid4().hex[:16]
        _STOP_CARD = {
            "token": token,
            "anchor": anchor,
            "watch": watch,
            "message_id": int(message_id),
            "session_id": watch.session_id,
            "turn": dict(watch.turn),
            "attempted": False,
            "closed": False,
        }
    if stale and str(stale) != str(message_id):
        _clear_stop_keyboard(stale)
    try:
        tg(
            "editMessageReplyMarkup",
            timeout=10,
            chat_id=CHAT_ID,
            message_id=int(message_id),
            reply_markup=_stop_markup(token),
        )
    except Exception as exc:  # noqa: BLE001 — 다음 앵커 편집이 버튼을 다시 싣는다
        print(f"{TUI_LOG_KEY} 중지 버튼 표시 실패: {exc}", file=sys.stderr)
    return True


def stop_button_markup(anchor):
    """진행 앵커 편집에 실을 버튼. 텍스트만 고치면 텔레그램이 버튼을 지운다."""
    with _STOP_LOCK:
        card = _STOP_CARD
        if not card or card.get("anchor") is not anchor or card.get("closed") or card.get("attempted"):
            return None
        return _stop_markup(card["token"])


def retire_stop_button(anchor):
    """앵커가 닫히거나 네이티브 턴이 끝나면 버튼을 거둔다. 거뒀으면 True."""
    if anchor is None:
        return False
    with _STOP_LOCK:
        card = _STOP_CARD
        if not card or card.get("anchor") is not anchor or card.get("closed"):
            return False
        card["closed"] = True
        message_id = card.get("message_id")
    _clear_stop_keyboard(message_id)
    return True


def _stop_screen_state():
    """running | blocked | idle | unknown — 화면만 본다. 키는 안 보낸다."""
    proc = _tmux("capture-pane", "-p", "-J", "-t", TMUX_PANE)
    if getattr(proc, "returncode", 1):
        return "unknown"
    plain = _strip_ansi(proc.stdout or "").lower()
    if any(marker.lower() in plain for marker in STOP_BLOCKING_MARKERS):
        return "blocked"
    if any(marker.lower() in plain for marker in STOP_RUNNING_MARKERS):
        return "running"
    return "idle"


def press_stop(token, message_id):
    """카드의 턴이 지금 돌 때만 Ctrl+C 를 한 번 보낸다. 반환 = (status, 안내문).

    클로드 TelegramStopButtons 와 같은 순서다: 확인 → 시도 기록 → 키 1회 → 버튼 제거.
    ★키는 확인과 같은 잠금 안에서 바로 보낸다. 버튼 제거(네트워크, 최대 수십 초)를 먼저 하면
      그사이 턴이 끝나고 다음 잡이 붙여넣은 칸이나 취소 중인 화면에 Ctrl+C 가 간다(검토 지적).
    확인한 누름은 결과와 상관없이 버튼을 거둔다 — 나중 누름이 재시도가 되지 않게.
    """
    token = str(token or "")
    delivered = None
    with _STOP_LOCK:
        card = _STOP_CARD
        live_mid = card and not card.get("closed") and str(card.get("message_id")) == str(message_id)
        if (not card or not re.fullmatch(r"[0-9a-f]{16}", token) or card.get("token") != token
                or str(card.get("message_id")) != str(message_id)):
            status = "stale"
        elif card.get("attempted"):
            status = "already"
        elif card.get("closed"):
            status = "ended"
        else:
            watch = card["watch"]
            watch.poll()
            if watch.ended or not watch.turn or watch.turn.get("offset") != card["turn"].get("offset"):
                status = "ended"
            elif ((tui_session_id() or "") != card["session_id"] or _stop_screen_state() != "running"
                    or model_composer_state() != "empty"):
                status = "rejected"
            else:
                card["attempted"] = True
                status = "send"
                try:
                    proc = _tmux("send-keys", "-t", TMUX_PANE, "C-c")
                    delivered = getattr(proc, "returncode", 1) == 0
                except Exception as exc:  # noqa: BLE001
                    print(f"{TUI_LOG_KEY} 중지 키 실패: {exc}", file=sys.stderr)
                    delivered = False
            card["closed"] = True
    if status == "stale":
        if not live_mid:
            _clear_stop_keyboard(message_id)
        return status, tr("This request has already ended.")
    # 이미 누른 카드도 지운다 — 늦게 도착한 진행 편집이 죽은 버튼을 다시 그릴 수 있다.
    _clear_stop_keyboard(message_id)
    if status == "already":
        return status, tr("Stop was already requested. Check the result before trying again.")
    if status == "ended":
        return status, tr("This request has already ended.")
    if status == "rejected":
        return status, tr("The running task changed. Check the current card or local screen.")
    if not delivered:
        return "uncertain", tr("Stop delivery is unconfirmed. Check the local screen; do not retry.")
    time.sleep(STOP_SETTLE_SEC)
    if _stop_screen_state() == "blocked":
        return "sent", tr("Grok is asking in the terminal whether to stop its running subagents too. Choose there.")
    return "sent", tr("Stop requested. Waiting for confirmation.")


def maybe_busy_inject_telegram(text, source):
    """넣었으면 ★회수 잡 meta(dict) 를 돌려준다. 안 넣었으면 False.

    사람 텔레그램만. 기계(local/directive)는 산 턴을 끊지 않게 줄 세움 유지.
    /clear·/new 는 기존 reset 경로가 먼저 가져간다.

    ⚠️ 제거 금지 (DO NOT REMOVE) — 이 반환값이 ★답이 폰으로 오는 유일한 끈이다
      (T-260830-040). 종전엔 True 를 돌려주고 「큐에 넣지 마라」는 뜻으로 썼는데,
      그 결과 삽입분에는 ★기다리는 주체도 배달하는 주체도 없었다. 실사고
      2026-08-30 18:26~18:47 macOS 노드(사용자 신고): 확인버튼으로 넣은 질문에 그록이
      2분 1초 만에 답을 다 써 놨는데 폰은 끝까지 조용했다. 실측 = health.json
      enqueued=1/done=1(재시작 18:13 뒤 잡 1건), /tmp/grok-bridge.log 18:34:29 정지,
      tmux 창엔 답 + `Worked for 2m1s`.
      ★baseline 은 ★붙여넣기 직전에 재야 한다 — 잡이 시작될 때 다시 재면 그 사이에
      붙은 답을 「원래 있던 것」으로 세고 영원히 기다린다.
    """
    if not TUI_BUSY_INJECT or CHAT_LANE != "tui":
        return False
    if source != "telegram":
        return False
    if not _TUI_JOB_ACTIVE.is_set():
        return False
    if slash_token(text) in TUI_RESET_TOKENS:
        return False
    # 질문 카드·하위 작업 확인 창이 열려 있으면 Enter·숫자가 그 창의 선택이 된다 —
    #   붙이지 않고 일반 대기열로 보낸다 (T-261013-033 검토 지적).
    prompt_open = _stop_screen_state() == "blocked"
    if prompt_open:
        print(f"{TUI_LOG_KEY} 그록 선택 창이 열려 있음 — busy 삽입 대신 대기열", file=sys.stderr)
        return False
    # 질문·도구 허가 카드가 떠 있으면 글과 Enter 가 그 카드의 답이 된다(허가 카드의 기본 선택은 허락이다).
    #   GRB_QUESTION_BUTTONS 와 상관없이 키를 하나도 넣지 않고 대기열로 보낸다 (T-261224-114).
    if _ask_card_blocks_text():  # ask guard
        print(f"{TUI_LOG_KEY} 그록 질문·허가 카드가 떠 있음 — busy 삽입 대신 대기열", file=sys.stderr)
        _tell_card_first()
        return False
    # 앞서 막힌 우리 글이 입력칸에 남아 있으면 이 글이 그 뒤에 이어 붙는다. 같이 줄을 선다 (T-261225-034).
    if _TUI_LEFTOVER:  # leftover guard
        return False
    try:
        baseline = len(_read_history_rows(tui_history_path()))
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} busy 삽입 baseline 실패: {exc}", file=sys.stderr)
        baseline = 0
    try:
        _tui_interrupt_paste(text)
    except GrokCardBlocked:
        print(f"{TUI_LOG_KEY} 넣는 사이 카드가 떴다 — busy 삽입 대신 대기열", file=sys.stderr)
        _tell_card_first()
        return False
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} busy 삽입 실패 — 큐로 넘김: {exc}", file=sys.stderr)
        return False
    print(f"{TUI_LOG_KEY} busy 중 텔레그램 대기열 삽입", file=sys.stderr)
    try:
        offer_send_now_card()
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 즉시입력 안내 실패: {exc}", file=sys.stderr)
    return {"kind": "injected_harvest", "baseline": baseline}


def process_injected_harvest(source, text, meta, task_id=None):
    """busy 삽입분의 답을 건져 폰으로 보낸다 (T-260830-040).

    붙여넣기는 maybe_busy_inject_telegram 이 이미 했다 — 여기서는 ★기다렸다가
    배달만 한다. 다시 붙여넣으면 같은 질문이 두 번 돈다.

    ★배달은 커서 기준(harvest_orphaned_tui_finals)으로만 한다. 끊긴 앞 잡의
    대기 시작점은 삽입분보다 앞이라 ★같은 최종답을 먼저 집어 배달할 수 있는데,
    그때 여기서 또 보내면 폰에 같은 답이 두 통 뜬다. 커서가 그걸 막는다.

    끝내 답이 없으면 ★조용히 끝내지 않는다 — 이 사고의 실제 피해가 침묵이었다.
    """
    try:
        baseline = int((meta or {}).get("baseline") or 0)
    except (TypeError, ValueError):
        baseline = 0
    typing_stop = start_typing()
    progress = _GrokProgressAnchor(task_id)
    progress.update(_tui_progress_line([], 0))
    waited_ok = False
    reason = ""
    try:
        with GROK_LOCK:
            _close_local_progress()
            try:
                _tui_wait_for_final(tui_history_path(), baseline, on_progress=progress.update, rescue_prompt=text, request_text=text)
                waited_ok = True
            except GrokExecError as exc:
                reason = str(exc)
            except Exception as exc:  # noqa: BLE001
                reason = f"내부 오류: {exc}"
    finally:
        typing_stop.set()
        progress.close(
            waited_ok,
            reset="레인을 되세웠" in reason,
            reason=None if waited_ok else reason,
        )
    try:
        sent = harvest_orphaned_tui_finals(source, task_id=task_id)
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 삽입분 회수 실패: {exc}", file=sys.stderr)
        sent = 0
        reason = reason or f"회수 실패: {exc}"
        waited_ok = False
    if sent:
        print(f"{TUI_LOG_KEY} 삽입분 회수 {sent}건", file=sys.stderr)
        _tui_inflight_clear()
        return
    if waited_ok:
        # 끊긴 앞 잡이 같은 답을 이미 배달했다 — 커서가 막은 ★정상 갈래다.
        print(f"{TUI_LOG_KEY} 삽입분 회수 0건 — 앞 잡이 이미 배달", file=sys.stderr)
        return
    mirror_error(source, reason or "삽입분 답이 안 왔다 — 창을 확인해라", task_id=task_id)


def _tui_rescue_after_rotation(prompt, started_at):
    """실패 직전 1회 — 갈린 대화에서 ★이 질문의 답을 건진다 (T-260825-003).

    반환 = (답 문자열 or "", 핀을 옮겼는가).

    ⚠️ 제거 금지 (DO NOT REMOVE) — 발사 직전 추종(_tui_paste)만으로는 이 사고를 못 막는다.
      실사고 2026-08-24 22:17 KST (macOS 노드): 그록 TUI 는 멀쩡히 일해서 22:17 에 조직도 작업을
      끝내고 답까지 썼는데(PR 머지·배포 완료), 브릿지는 하루 전 죽은 일기장
      (핀=05d0ee83…, 마지막기록 8/23 23:17)을 보며 기다렸고 사용자 폰에는 ★2시간 동안
      한 글자도 안 갔다. 00:20 실패 통지에는 「rotated … 살아있는쪽=01a02f49…
      마지막기록 00:18:53」 이 ★정확히 찍혔는데도 핀은 그대로였다 — 아는데 안 옮겼다.
      그래서 다음 질문도 같은 죽은 파일을 보고 또 침묵했을 것이다(수동 개입으로 끊었다).

    ★남의 답을 배달하지 않는다 = 두 겹으로 확인한 뒤에만 건진다.
      ① 살아있는 일기장이 ★이 잡이 시작된 뒤에 쓰였다 (그 전 기록이면 남의 턴이다)
      ② 그 최종답 ★바로 앞의 질문이 내가 보낸 질문이다 (정규화된 원문 전체 일치)
      하나라도 어긋나면 건지지 않고 종전대로 실패를 올린다. ★핀 이동은 그래도 남는다 —
      다음 턴이 살아있는 대화를 보게 하는 것이 회수 실패보다 중요하다.
    """
    if not TUI_RESCUE_ON_ROTATION:
        return "", False
    expected = strip_reply_style_instruction((prompt or "").strip())
    rot = tui_session_rotation()
    if rot["verdict"] != "rotated":
        return "", False
    # ★잡보다 먼저 쓰인 일기장은 이 턴의 증거가 아니다.
    if not rot["live_mtime"] or rot["live_mtime"] < started_at:
        print(
            f"{TUI_LOG_KEY} 갈림 회수 안 함 — 살아있는쪽이 이 잡 시작 뒤에 안 쓰였다",
            file=sys.stderr,
        )
        return "", False
    if not tui_follow_session_rotation():
        return "", False
    if not expected:
        return "", True
    try:
        rows = _read_history_rows(tui_history_path())
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 갈림 회수 — 새 일기장을 못 읽었다: {exc}", file=sys.stderr)
        return "", True
    finals = _tui_final_answer_indices(rows)
    if not finals:
        return "", True
    pos = finals[-1]
    if _tui_answer_origin(rows, pos)[2]:
        return "", True
    for back in range(pos - 1, -1, -1):
        question = strip_reply_style_instruction(_tui_user_query_text(rows[back]))
        if not question:
            continue
        # ★가장 가까운 질문 ★하나만 본다. 더 뒤로 가면 옛 질문에 새 답을 붙인다.
        if question == expected:
            print(f"{TUI_LOG_KEY} 갈린 대화에서 답 회수 (핀 이동 후)", file=sys.stderr)
            return str(rows[pos].get("content") or "").strip(), True
        print(
            f"{TUI_LOG_KEY} 갈림 회수 안 함 — 마지막 답 앞의 질문이 내 질문이 아니다",
            file=sys.stderr,
        )
        return "", True
    return "", True


def _tui_wait_for_final(path, baseline, on_progress=None, rescue_prompt="", request_text="", turn_watch=None):
    """baseline 이후 최종답 1개를 기다린다. 없으면 GrokExecError.

    run_grok_tui 와 재기동 회수가 같은 대기 루프를 쓴다 — 잘라내는 기준이
    갈리면 회수 쪽이 답을 버리고 본 루프만 성공하는 구멍이 생긴다.

    turn_watch(T-261013-033) = 이 잡에 묶인 그록 네이티브 턴. 붙여넣기 뒤 첫 턴이 이 질문일
    때만 쓴다. 턴이 묶이면 진행 카드에 「중지」를 붙이고, 사람이 멈춘 취소로 끝나면 무진전
    상한을 기다리지 않고 바로 끝낸다. 완료·오류·그 밖의 취소는 종전 판정 그대로다.
    """
    _TUI_RESET.clear()
    started = time.time()
    hard_deadline = started + TUI_ANSWER_TIMEOUT
    last_progress = started
    last_history = started  # T-260831-013: 행이 실제로 붙은 시각. 소프트 idle 연장이 못 건드린다.
    last_emit = started - TUI_PROGRESS_INTERVAL
    seen_rows = 0
    reported = []
    stall_first_seen = {}
    stall_alerted = set()
    stop_reason = None
    last_progress_line = None
    # on_progress 가 돌려주는 배달 모드. "anchor" = 말풍선 1통을 고쳐 쓰는 중,
    #   "message" = 새 말풍선 경로(앵커 실패·기능 OFF), "" = 아직 한 통도 안 보냄.
    progress_mode = ""
    # 이 잡이 붙여넣은 질문이 붙여넣기 뒤 첫 턴인가 (None = 아직 모름, T-261013-033).
    turn_owner = None
    card_watch = _CardWatch()
    task_id = getattr(getattr(on_progress, "__self__", None), "task_id", None)
    session_id = _history_session_id(path)
    public_progress = _GrokPublicProgress(f"{path}:{baseline}:{request_text.strip()}",
                                          task_id=task_id, session_id=session_id)

    def _request_rows(rows):
        if not request_text:
            return rows
        needle = request_text.strip()
        last = None
        for idx, row in enumerate(rows):
            if _tui_user_query_text(row) == needle:
                last = idx
        if last is None:
            # An older turn may finish between the busy insertion and its user row.
            return []
        if _turn_mirror.handoff_context(request_text, NAME, "grok"):
            _deliver_local_tui_prompt(request_text, (tui_session_id(), baseline + last, needle))
        following = rows[last + 1:]
        for stop, item in enumerate(following):
            if _tui_user_query_text(item) or _tui_is_background_completion(item):
                return following[:stop]
        return following

    def _emit_progress():
        nonlocal last_emit, last_progress_line, progress_mode
        if not on_progress:
            return
        now = time.time()
        # dedup 기준선은 ★시계를 뺀 문장이다 — 시계를 넣으면 매번 달라져 dedup 이 죽는다.
        base = _tui_progress_line(reported)
        line = _tui_progress_line(reported, now - started)
        try:
            progress_mode = on_progress(line) or "message"
            last_progress_line = base
        except Exception as exc:  # noqa: BLE001
            print(f"{TUI_LOG_KEY} 진행 발신 실패: {exc}", file=sys.stderr)
        last_emit = time.time()

    def _progress_interval():
        """즉시 첫 표시 후에는 같은 메시지를 기본 30초마다 갱신한다."""
        if progress_mode == "anchor":
            return TUI_PROGRESS_EDIT_INTERVAL
        return TUI_PROGRESS_INTERVAL

    while True:
        if _TUI_RESET.is_set():
            raise GrokExecError("/clear 로 레인을 되세웠다")
        if _telegram_text_in_line():
            card_watch.look()
        path, baseline, moved_to_store = _tui_prefer_session_store(path, baseline)
        if moved_to_store and turn_watch is not None:
            # 넣을 때 파일이 없던 새 대화다. 지금 도는 턴은 이 글의 턴이다.
            turn_watch = _turn_watch_for(path, session_id, open_turn=True)
        rows, baseline = _tui_rebaseline_if_compacted(path, baseline)
        fresh = _request_rows(rows[baseline:])
        public_delivered = public_progress.flush(fresh)
        # ★진전 신호 = 히스토리 행 증가. reasoning·tool_call·tool_result 전부 포함한다
        #   (최종답변 행만 세면 도구를 오래 쓰는 턴이 「무진전」으로 잘린다 — 그게 원 증상이다).
        #   이미 매 폴에서 읽던 값이라 추가 비용 0.
        if len(fresh) > seen_rows:
            seen_rows = len(fresh)
            last_progress = time.time()
            last_history = last_progress
        for detail in _tui_tool_call_details(fresh):
            if detail not in reported:
                reported.append(detail)
                # T-260821-039: 종전 문구는 "(거부 기대)" 였다. 도구가 열린 지금은 정반대라
                #   로그가 진단을 거꾸로 이끈다(실측: 개방 검증 왕복에서 성공한 3종이
                #   전부 "거부 기대" 로 찍혔다). 판정엔 무영향이고 문구만 바로잡는다.
                print(f"{TUI_LOG_KEY} 도구 사용: {detail['name']}", file=sys.stderr)
        observed_at = time.time()
        open_calls = _tui_open_tool_calls(fresh)
        for call_id in open_calls:
            stall_first_seen.setdefault(call_id, observed_at)
        for call_id in list(stall_first_seen):
            if call_id not in open_calls:
                stall_first_seen.pop(call_id, None)
        finals = _tui_final_answer_rows(fresh)
        if finals:
            if not public_delivered:
                time.sleep(TUI_POLL_INTERVAL)
                continue
            return str(finals[-1].get("content") or "").strip()
        ended = None
        if turn_watch is not None:
            try:
                if turn_owner is None:
                    turn_owner = _tui_turn_owner(rows[baseline:], request_text)
                if turn_owner is False:
                    print(f"{TUI_LOG_KEY} 다른 턴이 먼저 시작됨 — 턴 감시 끔", file=sys.stderr)
                    turn_watch = None
                else:
                    turn_watch.poll()
                    anchor = getattr(on_progress, "__self__", None)
                    if turn_watch.ended:
                        retire_stop_button(anchor)
                        ended = turn_watch.ended if turn_owner else None
                    elif turn_watch.turn and turn_owner:
                        offer_stop_button(anchor, turn_watch)
            except Exception as exc:  # noqa: BLE001 — 감시가 깨져도 답은 종전 판정으로 받는다
                print(f"{TUI_LOG_KEY} 턴 감시 실패 — 종전 판정으로 계속: {exc}", file=sys.stderr)
                turn_watch = None
                ended = None
        # 사람이 멈춘 취소만 바로 끝낸다. 오류는 그록이 대개 다음 턴으로 이어 가므로
        # (macOS 노드 실기록 48건 중 45건) 종전 판정이 그 턴의 답을 받는다(검토 지적).
        if (ended and ended["outcome"] == "cancelled" and ended["trigger"] in USER_CANCEL_TRIGGERS
                and time.time() - ended["at"] >= TUI_TURN_END_GRACE):
            raise GrokTurnCancelled(ended["trigger"])
        # 새 그록: 화면은 쉬는데 기록에 답이 없다 — 거절·취소로 말 없이 끝난 턴이다 (T-261225-088).
        #   종전에는 180초 무진전까지 기다려서 그동안 다음 글이 못 들어갔다. 기록이 화면보다 늦을 수
        #   있어 유예를 두고, 방금 읽은 것이 지금 파일의 것일 때만 놓는다. 답이 있으면 위에서 이미 돌려줬다.
        if (ended and ended["outcome"] == SCREEN_REST and _history_read_ok(path)
                and time.time() - ended["at"] >= TUI_TURN_END_GRACE):
            raise GrokTurnCancelled(SCREEN_REST)
        now = time.time()
        if TUI_STALL_ALERT_SEC:
            for call_id, detail in open_calls.items():
                if call_id in stall_alerted:
                    continue
                if now - stall_first_seen[call_id] < TUI_STALL_ALERT_SEC:
                    continue
                stall_alerted.add(call_id)
                try:
                    alert = _tui_stall_alert_line(detail, now - stall_first_seen[call_id])
                    if on_progress and public_delivered:
                        on_progress(alert)
                    elif public_delivered:
                        deliver_mesh_event("report", alert)
                except Exception as exc:  # noqa: BLE001
                    print(f"{TUI_LOG_KEY} 박힘 경보 발신 실패: {exc}", file=sys.stderr)
        stage_changed = _tui_progress_line(reported) != last_progress_line
        if public_delivered and on_progress and (now - last_emit >= _progress_interval() or
                            (stage_changed and now - last_emit >= 2)):
            _emit_progress()
        # ★조용한 실패가 제일 나쁘다 — 왜 잘렸는지를 문구로 가른다. 사용자 폰에 그대로 뜬다.
        #   ★단, 이 턴에서 도구를 이미 썼으면 침묵은 생각·다음 도구 대기다. 실패로 뒤집으면
        #     typing 이 꺼지고 폰엔 「고장난 줄」만 남는다(T-260822-068, 22:02~22:28 26분 무신호).
        if now - last_progress >= TUI_IDLE_TIMEOUT:
            # ★죽은 턴 판정 (T-260827-022): 무진전 창이 열린 뒤 REPL 이 실측 idle 이면
            #   이 턴은 취소·중단으로 끝난 것이다 — reported·tool_in_flight 와 무관하게
            #   즉시 놓는다. 종전엔 도구를 한 번이라도 쓴 턴은 이 컷이 영구히 꺼져
            #   취소된 턴이 워커를 총 상한(7200s)까지 인질로 잡았다 (실사고 2026-08-27
            #   제어 노드 2회: 53m 취소 후 2h21m 동결 T-260827-001, 재기동 후 inflight
            #   회수 대기가 같은 자리에서 재동결 — 「답이안와」 22:07 유실).
            if _tui_turn_dead_confirmed():
                stop_reason = (
                    f"{TUI_IDLE_TIMEOUT}s 무진전 + REPL idle 2연속 실측 — "
                    "턴이 취소·중단된 것으로 판정"
                )
                break
            if not _tui_tool_in_flight(fresh) and not reported:
                stop_reason = f"{TUI_IDLE_TIMEOUT}s 동안 새 출력이 없었다(무진전)"
                break
            # 살아있는 턴(REPL busy 실측) — 다음 무진전 창까지 프로브를 쉰다.
            # ★last_history 는 여기서 안 건드린다 (T-260831-013). 소프트 idle 연장이
            #   하드 상한의 시계를 리셋하면 상수가 있어도 2시간 인질이 재발한다.
            last_progress = now
            if public_delivered and not _tui_tool_in_flight(fresh) and reported:
                _emit_progress()
        if now - last_history >= TUI_IDLE_HARD_TIMEOUT:
            stop_reason = (
                f"{TUI_IDLE_HARD_TIMEOUT}s 동안 히스토리 행이 안 붙었다(무진전 하드 상한)"
            )
            break
        if now >= hard_deadline:
            stop_reason = (
                f"총 상한 {TUI_ANSWER_TIMEOUT}s 초과 — 계속 움직이는데 답이 안 끝났다"
            )
            break
        time.sleep(TUI_POLL_INTERVAL)

    # T-260823-007: 잘린 직후 TUI 가 답을 마무리하면 그 답을 버린 채 다음 붙여넣기를
    #   하지 않는다.
    # T-260825-003: 창의 정본은 유예. max(유예, 총상한) 은 무진전 컷 뒤에도 2시간을
    #   더 쥐었다. 총상한으로 잘렸고 진전이 있으면(T-260823-048) 유예 창을 진전마다
    #   다시 연다. GRB_TUI_HARVEST_FOLLOW=0 이면 종전 max(유예, 총상한).
    if TUI_LATE_HARVEST_GRACE > 0:
        follow = bool(TUI_HARVEST_FOLLOW) and stop_reason and "총 상한" in stop_reason
        if TUI_HARVEST_FOLLOW:
            harvest_until = time.time() + TUI_LATE_HARVEST_GRACE
        else:
            harvest_until = time.time() + max(
                TUI_LATE_HARVEST_GRACE, TUI_ANSWER_TIMEOUT
            )
        seen_harvest = seen_rows
        while time.time() < harvest_until:
            if _TUI_RESET.is_set():
                raise GrokExecError("/clear 로 레인을 되세웠다")
            rows, baseline = _tui_rebaseline_if_compacted(path, baseline)
            fresh = _request_rows(rows[baseline:])
            public_delivered = public_progress.flush(fresh)
            if follow and (
                len(fresh) > seen_harvest or _tui_tool_in_flight(fresh)
            ):
                seen_harvest = max(seen_harvest, len(fresh))
                harvest_until = time.time() + TUI_LATE_HARVEST_GRACE
            finals = _tui_final_answer_rows(fresh)
            if finals:
                if not public_delivered:
                    harvest_until = time.time() + TUI_LATE_HARVEST_GRACE
                    time.sleep(TUI_POLL_INTERVAL)
                    continue
                print(
                    f"{TUI_LOG_KEY} 늦은 회수 ({stop_reason})",
                    file=sys.stderr,
                )
                return str(finals[-1].get("content") or "").strip()
            now = time.time()
            if public_delivered and on_progress and now - last_emit >= _progress_interval():
                _emit_progress()
            time.sleep(TUI_POLL_INTERVAL)

    attempted = [str(item.get("name") or "?") if isinstance(item, dict) else str(item) for item in reported]
    suffix = f" (도구 시도: {', '.join(attempted[:3])})" if attempted else ""
    # ★조용히 자르지 않는다 (T-260824-028). 이 사고의 진짜 피해는 「잘린 것」이 아니라
    #   「왜 잘렸는지 아무도 모른 것」이었다. 답이 없어 보이면 ★보던 일기장부터 의심한다.
    #   실사고: 터미널은 27초 만에 답 완성, 폰엔 「180s 무진전」 — 다른 파일을 보고 있었다.
    diag = ""
    try:
        diag = tui_rotation_diagnosis()
    except Exception as exc:  # noqa: BLE001
        diag = f"(세션 갈림 판정 실패: {exc})"
    # ★진단이 「갈렸다」를 말하는 ★그 자리에서 핀을 옮기고 답을 건진다 (T-260825-003).
    #   종전은 갈림을 문구로만 알리고 끝나서, 답이 살아있는 일기장에 멀쩡히 적혀 있어도
    #   버려졌고 ★다음 턴도 같은 죽은 파일을 봤다.
    moved = False
    if rescue_prompt:
        try:
            rescued, moved = _tui_rescue_after_rotation(rescue_prompt, started)
        except Exception as exc:  # noqa: BLE001
            rescued = ""
            print(f"{TUI_LOG_KEY} 갈림 회수 실패: {exc}", file=sys.stderr)
        if rescued:
            return rescued
    if diag:
        diag = " · " + diag
    if moved:
        diag += " · ★핀을 살아있는 대화로 옮겼다 — 다시 물어보면 그쪽에서 답한다"
    raise GrokExecError(f"tmux 세션에서 답이 안 왔다 — {stop_reason}{suffix}{diag}")


def run_grok_tui(prompt, on_progress=None, source=None):
    """상주 TUI 에 주입하고 세션 JSONL 에서 새 최종답변을 읽는다.

    ★화면(capture-pane)은 읽지 않는다 — crb 가 세운 계약이고, 화면은 렌더 폭·스크롤·
    스피너에 따라 같은 답이 달라 보인다.

    ★도구 시도(tool_calls)를 만나도 답이 오면 답을 배달한다. TUI 의 차단은 제거가 아니라
    거부라 시도 자체는 정상적으로 날 수 있기 때문이다 — 시도를 이유로 답을 버리면 그건
    유실이다. 대신 grep 가능한 키로 남기고, 굶은 채 끝나면 그 이름을 진단에 싣는다.
    """
    if not tui_session_alive():
        raise GrokExecError(tui_dead_message())
    watch_box = {}

    def remember_submission(session_id, path, baseline):
        # 네이티브 턴 경계의 기준선도 첫 tmux 입력 전에 잰다 (T-261013-033).
        watch_box["watch"] = _turn_watch_for(path, session_id)
        # 세션 추종 뒤, 첫 tmux 입력 전에 기록해야 재기동도 같은 턴을 회수한다.
        _tui_inflight_write(
            {
                "session_id": session_id,
                "baseline": baseline,
                "source": source or _JOB_SOURCE or "telegram",
                "preview": (prompt or "").strip().splitlines()[0][:80] if prompt else "",
                "request_text": prompt or "",
            }
        )

    # 카드를 기다린 뒤라면 허락받은 턴이 돌고 있을 수 있다. 빈 입력칸의 C-c 는 그 턴을 멈추므로 비울 것이
    # 없으면 비우기를 건너뛴다 (T-261225-034).
    waited = _CARD_WAITED.is_set()
    _CARD_WAITED.clear()
    try:
        session_id, path, baseline = _tui_paste(
            prompt, before_submit=remember_submission,
            clear_composer=not (waited and model_composer_state() == "empty"))
    except GrokCardBlocked:
        _tui_inflight_clear()  # 넣지 않은 질문의 답을 재기동 뒤에 기다리지 않는다
        raise
    # rescue_prompt = 실패했을 때 「이 답이 ★내 질문의 답인가」를 대조할 원문 (T-260825-003).
    # request_text = 이 질문이 적힌 구간만 성공이다. 다른 프로세스·이전 최종답은 제외한다.
    answer = _tui_wait_for_final(
        path,
        baseline,
        on_progress=on_progress,
        rescue_prompt=prompt,
        request_text=prompt,
        turn_watch=watch_box.get("watch"),
    )
    return answer, None, session_id


def _remember_session(chat_id, returned_sid):
    if returned_sid:
        write_session_uuid(chat_id, returned_sid)


def _execute_with_session(chat_id, prompt, on_progress=None):
    if CHAT_LANE == "tui":
        if tui_session_alive():
            answer, cost_usd, _session_id = run_grok_tui(prompt, on_progress=on_progress)
            return answer, cost_usd
        if not TUI_FALLBACK_HEADLESS:
            # ★fail-closed 가 기본이다. 보이는 세션이 죽었는데 조용히 안 보이는 레인으로
            #   답하면 사용자 화면엔 답이 오고 세션은 죽은 채 남는다 — 그게 은폐다.
            raise GrokExecError(tui_dead_message())
        print(
            f"{TUI_LOG_KEY} tmux 세션 부재 — headless 폴백(GRB_TUI_FALLBACK_HEADLESS opt-in)",
            file=sys.stderr,
        )

    stored = read_session_uuid(chat_id)
    if stored:
        try:
            answer, cost_usd, returned_sid = run_grok(prompt, stored)
            _remember_session(chat_id, returned_sid or stored)
            return answer, cost_usd
        except GrokExecError as exc:
            # resume 실패 시 다른 가짜 uuid 로 다시 -s 하지 않는다 (T-260819-004).
            # 그 경로는 180초 침묵 후 같은 실패를 반복한다.
            print(f"grok resume 실패, 세션 플래그 없이 신규: {exc}", file=sys.stderr)
            clear_session_uuid(chat_id)
    answer, cost_usd, returned_sid = run_grok(prompt, None)
    _remember_session(chat_id, returned_sid)
    return answer, cost_usd


SUGGESTED_CALLBACK_PREFIX = "grb-sr"
SUGGESTED_BUTTON_TEXT = "확인"
SUGGESTED_SENT_BUTTON_TEXT = "✅ 보냄"
SUGGESTED_DONE_CALLBACK = f"{SUGGESTED_CALLBACK_PREFIX}:done"
SUGGESTED_STORE_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.suggested.json")
SUGGESTED_STORE_MAX = 40


def _read_suggested_store():
    try:
        with open(SUGGESTED_STORE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_suggested_store(store):
    tmp = SUGGESTED_STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, SUGGESTED_STORE_FILE)


def register_suggested_reply(text):
    """문구를 짧은 id 로 저장한다. Telegram callback_data 는 64바이트 한도."""
    phrase = (text or "").strip()
    if not phrase:
        return ""
    store = _read_suggested_store()
    cid = uuid.uuid4().hex[:12]
    store[cid] = {"text": phrase, "ts": time.time()}
    if len(store) > SUGGESTED_STORE_MAX:
        ordered = sorted(store.items(), key=lambda item: float((item[1] or {}).get("ts") or 0))
        for old_id, _ in ordered[: len(store) - SUGGESTED_STORE_MAX]:
            store.pop(old_id, None)
    _write_suggested_store(store)
    return cid


def remember_suggested_message_id(cid, message_id):
    """버블 발신 후 message_id 를 붙여 둔다. 콜백에 message 가 비어도 버튼을 바꿀 수 있다."""
    key = str(cid or "")
    if not key or not message_id:
        return
    store = _read_suggested_store()
    rec = store.get(key)
    if not isinstance(rec, dict):
        return
    try:
        rec["message_id"] = int(message_id)
    except (TypeError, ValueError):
        return
    store[key] = rec
    _write_suggested_store(store)


def take_suggested_reply(cid):
    """한 번 쓰면 지운다. (문구, 저장해 둔 message_id) 를 돌려준다."""
    key = str(cid or "")
    if not key:
        return "", None
    store = _read_suggested_store()
    rec = store.pop(key, None)
    if rec is not None:
        _write_suggested_store(store)
    if isinstance(rec, dict):
        mid = rec.get("message_id")
        return str(rec.get("text") or "").strip(), mid
    return str(rec or "").strip(), None


def suggested_confirm_markup(cid):
    if not cid or not SUGGESTED_REPLY_CONFIRM:
        return ""
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": tr(SUGGESTED_BUTTON_TEXT), "callback_data": f"{SUGGESTED_CALLBACK_PREFIX}:{cid}"}]
            ]
        },
        ensure_ascii=False,
    )


def suggested_sent_markup():
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": SUGGESTED_SENT_BUTTON_TEXT, "callback_data": SUGGESTED_DONE_CALLBACK}]
            ]
        },
        ensure_ascii=False,
    )


def mark_suggested_pressed(chat_id, message_id):
    """눌렀다는 표시 — 버튼을 ✅ 보냄 으로 바꾼다. 실패해도 입력은 이미 넣는다."""
    if not chat_id or not message_id:
        return
    try:
        res = tg(
            "editMessageReplyMarkup",
            timeout=10,
            chat_id=chat_id,
            message_id=int(message_id),
            reply_markup=suggested_sent_markup(),
        )
        if not res or not res.get("ok"):
            print(f"suggested button mark 실패: {res}", file=sys.stderr)
    except (TypeError, ValueError, Exception) as exc:  # noqa: BLE001
        print(f"suggested button mark 실패: {exc}", file=sys.stderr)


MODEL_CALLBACK_PREFIX = "grb-model:"
MODEL_OPTION_CALLBACK_PREFIX = "grb-model-option:"
MODEL_VERIFY_TIMEOUT = 3.0
MODEL_PICKER_TTL = 600
_MODEL_PICKER = {}
_MODEL_PICKER_LOCK = threading.RLock()

# ── 미응답 선택 카드 고정 (T-261107-009) ──────────────────────────────────────
# 답을 기다리는 카드 = 모델 선택 카드(모델→컨텍스트→effort). 열려 있는 동안 개인 대화
# 상단에 조용히 고정하고, 답·만료·세션 교체·재시작으로 닫히면 그 카드만 해제한다.
# 고정은 표시일 뿐 답변·권한이 아니다. 틱당 API 호출 1회, 행위별 60초 간격 최대 3회,
# 호출 전에 소유 필드를 저장하므로 응답을 잃어도 그 카드만 해제할 수 있다.
# 잠금 순서: 선택 카드 잠금 → 고정 저장소 잠금 (반대 순서로는 잡지 않는다).
QUESTION_PIN_FILE = os.path.join(STATE_DIR, f"grok-bridge-{NAME}.question-pins.json")
QUESTION_PIN_RETRY_SECONDS = 60
QUESTION_PIN_MAX_ATTEMPTS = 3
QUESTION_PIN_TICK_INTERVAL = max(1, int_env("GRB_QUESTION_PIN_TICK_INTERVAL", 5))
_QUESTION_PIN_FIELDS = ("pin_managed", "pin_confirmed", "pin_action", "pin_attempts", "pin_retry_at")
_QUESTION_PIN_LOCK = threading.RLock()
_QUESTION_PIN_WAKE = threading.Event()
_question_pin_clock = time.time


def _question_pins_load():
    try:
        with open(QUESTION_PIN_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _question_pins_save(items):
    os.makedirs(os.path.dirname(QUESTION_PIN_FILE), exist_ok=True)
    tmp = QUESTION_PIN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(items, fh, ensure_ascii=False)
    os.replace(tmp, QUESTION_PIN_FILE)


def _question_card_key(message_id):
    if isinstance(message_id, bool):
        return ""
    key = str(message_id).strip()
    return key if key.isdecimal() and int(key) > 0 else ""


def record_question_card(message_id, chat_id=None):
    """Remember a delivered card that waits for an answer. Durable state only, no network."""
    key = _question_card_key(message_id)
    if not key:
        return
    with _QUESTION_PIN_LOCK:
        items = _question_pins_load()
        items[key] = {"message_chat_id": str(CHAT_ID if chat_id is None else chat_id),
                      "created": _question_pin_clock(), "status": "open"}
        _question_pins_save(items)
    _QUESTION_PIN_WAKE.set()


def close_question_card(message_id):
    """The card got its answer or died. Unpinning happens on the next tick."""
    key = _question_card_key(message_id)
    if not key:
        return
    with _QUESTION_PIN_LOCK:
        items = _question_pins_load()
        item = items.get(key)
        if isinstance(item, dict) and item.get("status") != "closed":
            item["status"] = "closed"
            _question_pins_save(items)
    _QUESTION_PIN_WAKE.set()


def _question_card_pending(key, item, picker, session_id, now):
    """Pending = the picker still owns this card, within its TTL, for the current session."""
    if item.get("status") != "open":
        return False
    try:
        created = float(item.get("created", 0))
    except (TypeError, ValueError):
        return False
    if not 0 <= now - created < MODEL_PICKER_TTL:
        return False
    try:
        return (picker.get("message_id") == key
                and time.monotonic() - picker["created"] <= MODEL_PICKER_TTL
                and bool(session_id) and picker.get("session_id") == session_id)
    except (KeyError, TypeError):
        return False


def _tg_once(method, timeout=5, **params):
    """One attempt, no retry. The pin store counts attempts across ticks and restarts."""
    data = urllib.parse.urlencode(without_link_preview(method, params)).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{API}/{method}", data=data), timeout=timeout) as r:
            return json.load(r)
    except Exception as exc:  # noqa: BLE001
        print(f"tg {method} 실패: {exc}", file=sys.stderr)
        return None


def sync_question_pins():
    """Maintain only our card pins; one bounded Telegram operation per tick.

    Persist ownership before calling Telegram so a lost response cannot strand an
    unowned pin. Network I/O stays outside both locks to keep answers responsive.
    """
    chat_id = str(CHAT_ID)
    if not chat_id.isdecimal() or int(chat_id) <= 0:
        return
    with _MODEL_PICKER_LOCK:
        picker = dict(_MODEL_PICKER)
    session_id = tui_session_id()
    now = _question_pin_clock()
    with _QUESTION_PIN_LOCK:
        items = _question_pins_load()
        changed = False
        for key in list(items):
            item = items[key]
            if not isinstance(item, dict) or not _question_card_key(key):
                del items[key]
                changed = True
                continue
            if item.get("message_chat_id") != chat_id:
                continue  # Another chat's card: never touch it from this configuration.
            pending = _question_card_pending(key, item, picker, session_id, now)
            if pending and item.get("pin_confirmed") is True:
                continue
            if not pending and not item.get("pin_managed"):
                del items[key]  # Closed before it was ever pinned.
                changed = True
                continue
            action = "pinChatMessage" if pending else "unpinChatMessage"
            same_action = item.get("pin_action") == action
            if same_action and (item.get("pin_attempts", 0) >= QUESTION_PIN_MAX_ATTEMPTS
                                or now < item.get("pin_retry_at", 0)):
                continue
            attempt = item.get("pin_attempts", 0) + 1 if same_action else 1
            item.update(pin_managed=True, pin_confirmed=None, pin_action=action,
                        pin_attempts=attempt, pin_retry_at=now + QUESTION_PIN_RETRY_SECONDS)
            _question_pins_save(items)
            break
        else:
            if changed:
                _question_pins_save(items)
            return
    kwargs = dict(chat_id=chat_id, message_id=int(key))
    if pending:
        kwargs["disable_notification"] = "true"
    result = _tg_once(action, timeout=5, **kwargs)
    if not (isinstance(result, dict) and result.get("ok") is True and result.get("result") is True):
        return  # Keep bounded retry and ownership, without changing the answer.
    with _QUESTION_PIN_LOCK:
        items = _question_pins_load()
        item = items.get(key)
        if (not isinstance(item, dict) or item.get("pin_action") != action
                or item.get("pin_attempts") != attempt):
            return
        if pending:
            item["pin_confirmed"] = True
        else:
            del items[key]  # Unpinned and no longer ours.
        _question_pins_save(items)


def question_pin_tick():
    """One ticker step: wait for a wake-up or the interval, then sync once."""
    _QUESTION_PIN_WAKE.wait(QUESTION_PIN_TICK_INTERVAL)
    _QUESTION_PIN_WAKE.clear()
    try:
        sync_question_pins()  # ticked
    except Exception as exc:  # noqa: BLE001
        print(f"question pin sync 실패: {type(exc).__name__}: {exc}", file=sys.stderr)


def question_pin_ticker(stop_event=None):
    stop_event = stop_event or threading.Event()
    while not stop_event.is_set():
        question_pin_tick()


def available_models():
    """Ask this account's CLI catalog; never invent available model IDs."""
    proc = subprocess.run(
        [GROK_BIN, "models"], capture_output=True, text=True, timeout=15,
        stdin=subprocess.DEVNULL, env=grok_child_env(), cwd=ensure_chat_cwd(),
    )
    if proc.returncode:
        raise GrokExecError("모델 목록을 읽지 못했습니다")
    models = []
    for line in proc.stdout.splitlines():
        match = re.fullmatch(r"\s*[-*]\s+([A-Za-z0-9][A-Za-z0-9._:/-]*)(?:\s+\(default\))?\s*", line)
        if match and match[1] not in models:
            models.append(match[1])
    if not models:
        raise GrokExecError("CLI에서 선택 가능한 모델을 찾지 못했습니다")
    return models


def current_tui_model():
    return str(current_tui_model_settings().get("current_model_id") or "")


_ASKED_MODEL = re.compile(r"([^\[\]\s]+)(?:\[([^\[\]]*)\])?")


def _session_model_settings():
    """새 그록(2.0)이 대화 폴더에 적는 지금 모델. 그 파일이 없거나 옛 그록의 것이 더 새로우면 {} (T-261225-107).

    /model 이 되면 세 파일이 0.2초 안에 차례로 바뀐다(2.0.25 실측).
      grok-session-model   grok-4.7
      grok-session-effort  grok-4.7 다음 줄에 low
      grok-asked-model     grok-4.7[context=256k,reasoning_effort=low,fast=false]
    모델 이름이 grok-session-model 과 다른 파일은 아직 안 바뀐 것이라 쓰지 않는다. 못 읽은 값은 넣지 않는다.
    grok-asked-model 은 다음 턴이 돌면 지워진다. 그 뒤에는 창 크기와 빠름을 모른다.
    """
    folder = os.path.dirname(_session_store_path(tui_session_id()))
    named = os.path.join(folder, "grok-session-model")
    old = os.path.join(os.path.dirname(tui_history_path() or ""), "summary.json")
    try:
        if not folder or os.path.isfile(old) and os.stat(old).st_mtime_ns > os.stat(named).st_mtime_ns:
            return {}  # older Grok wrote last
    except OSError:
        return {}
    model = _read(named)
    if not model:
        return {}
    found = {"current_model_id": model}
    effort = _read(os.path.join(folder, "grok-session-effort")).split("\n")
    if len(effort) == 2 and effort[0] == model:  # same model
        found["reasoning_effort"] = effort[1].strip()
    asked = _ASKED_MODEL.fullmatch(_read(os.path.join(folder, "grok-asked-model")))
    if asked and asked[1] == model:  # same asked model
        values = dict(pair.partition("=")[::2] for pair in (asked[2] or "").split(","))
        size = re.fullmatch(r"([1-9]\d{0,6})([km])", values.get("context", ""))
        if size:
            found["context_window"] = int(size[1]) * _MODEL_WINDOW_UNITS[size[2]]
        if values.get("fast") in ("true", "false"):
            found["fast"] = values["fast"] == "true"
    return found


def current_tui_model_settings():
    current = _session_model_settings()
    if current:
        return current
    try:
        path = os.path.join(os.path.dirname(tui_history_path()), "summary.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _models_cache_path():
    """모델 목록 파일. 새 그록(2.0)은 agent-host/ 안에 둔다. 둘 다 있으면 나중에 쓰인 것이다 (T-261225-089)."""
    found = []
    for rank, parts in enumerate((("models_cache.json",), ("agent-host", "models_cache.json"))):
        path = os.path.join(GROK_HOME_EFFECTIVE, *parts)
        try:
            found.append((os.stat(path).st_mtime_ns, rank, path))
        except OSError:
            continue
    if not found:
        raise FileNotFoundError("models_cache.json")
    return max(found)[2]  # newest catalog


# 새 목록에서 effort 를 고르는 칸의 이름은 모델마다 다르다(2.0.25 실물 목록 60개).
_MODEL_EFFORT_IDS = ("reasoning_effort", "effort", "reasoning")
_MODEL_WINDOW_UNITS = {"k": 1000, "m": 1000000}


def _new_model_settings(entry):
    """새 그록 목록의 모델 하나. 고를 수 있는 값은 parameterDefinitions 에 있다.

    그 칸이 없으면 창 크기는 두 한도(보통·max)에서 읽고, effort 는 지어내지 않는다. 창 크기가 하나뿐이면
    고를 것이 없다: 그록은 모델이 창 크기를 둘 이상 줄 때만 /model 뒤에 창 크기를 받는다(2.0.25 설명서).
    fast 는 「빠름」을 켜고 끌 수 있는 모델에만 넣는다 (T-261225-107).
    """
    choices, fast = {}, False
    for item in entry.get("parameterDefinitions") or []:
        listed = item["parameterType"].get("enumParameter")
        if listed is not None:
            choices[item["id"]] = [row["value"] for row in listed["values"]]
        elif item["id"] == "fast" and item["parameterType"].get("booleanParameter") is not None:
            fast = True
    if "context" in choices:
        sizes = [re.fullmatch(r"([1-9]\d{0,6})([km])", value) for value in choices["context"]]
        if not all(sizes):
            raise ValueError("invalid context windows")
        windows = [int(size[1]) * _MODEL_WINDOW_UNITS[size[2]] for size in sizes]
    else:
        limits = [entry.get(key) for key in ("contextTokenLimit", "contextTokenLimitForMaxMode")]
        windows = [value for value in limits if value is not None]
        if any(type(value) is not int or value <= 0 for value in windows):
            raise ValueError("invalid context windows")
    windows = list(dict.fromkeys(windows))
    efforts = next((choices[key] for key in _MODEL_EFFORT_IDS if key in choices), None)
    if efforts is not None and (not efforts or not all(
            isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", value) for value in efforts)):
        raise ValueError("invalid effort")
    found = {"windows": windows if len(windows) > 1 else [],  # no window choice
             "efforts": list(dict.fromkeys(efforts or []))}
    return dict(found, fast=True) if fast else found


def available_model_settings(model):
    """Use the effective account's CLI cache, refreshed by available_models()."""
    try:
        with open(_models_cache_path(), encoding="utf-8") as fh:
            models = json.load(fh)["models"]
        if model not in models:  # 새 목록은 "0001" 같은 번호로 묶고 이름을 안에 적는다
            return _new_model_settings(next(entry for entry in models.values() if entry.get("name") == model))
        info = models[model]["info"]
        windows = info.get("context_windows") or [info["context_window"]]
        if (not isinstance(windows, list) or not windows
                or any(type(value) is not int or value <= 0 for value in windows)):
            raise ValueError("invalid context windows")
        efforts = []
        if type(info.get("supports_reasoning_effort")) is not bool:
            raise ValueError("missing effort capability")
        if info.get("supports_reasoning_effort"):
            for row in info["reasoning_efforts"]:
                value = row["value"]
                if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", value):
                    raise ValueError("invalid effort")
                if value not in efforts:
                    efforts.append(value)
            if not efforts:
                raise ValueError("missing efforts")
        return {"windows": list(dict.fromkeys(windows)), "efforts": efforts}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration) as exc:
        raise GrokExecError("model settings catalog unavailable") from exc


def _model_window_label(value):
    if value is None:
        return "—"  # 고를 창 크기가 없는 모델
    return f"{value // 1000}K" if value % 1000 == 0 else str(value)


def _send_model_option_card(selection, stage):
    """Caller holds picker lock. Each delivered step gets a single-use token."""
    previous_card = _MODEL_PICKER.get("message_id")
    _MODEL_PICKER.clear()
    selection = dict(selection, stage=stage, token=os.urandom(8).hex(), created=time.monotonic())
    if stage == "model":
        values = selection["models"]
        current = current_tui_model() if CHAT_LANE == "tui" else ""
        labels = [("✓ " if model == current else "") + model for model in values]
        body = tr('현재 세션 모델: {current}\n모델을 선택하세요. CLI 기본 모델도 함께 변경됩니다.\n직접 입력: /model <모델 ID>\n{models}', current=current or tr("미확인"), models="\n".join(values))
    elif stage == "window":
        values = selection["options"]["windows"]
        labels = [_model_window_label(value) for value in values]
        body = tr('모델: {model}\n컨텍스트 크기를 선택하세요.', model=selection["model"])
    else:
        values = selection["options"]["efforts"]
        labels = values
        body = tr('모델: {model}\n컨텍스트: {window}\neffort를 선택하세요.',
                  model=selection["model"], window=_model_window_label(selection["window"]))
    selection["values"] = values
    rows = [[{"text": label, "callback_data": f"{MODEL_OPTION_CALLBACK_PREFIX}{selection['token']}:{index}"}]
            for index, label in enumerate(labels)]
    result = deliver_mesh_event("copy_content", body, reply_markup=json.dumps({"inline_keyboard": rows}))
    mid = _first_sent_message_id(result)
    if mid:
        selection["message_id"] = str(mid)
        _MODEL_PICKER.update(selection)
        record_question_card(mid)
    if previous_card and previous_card != str(mid or ""):
        close_question_card(previous_card)


def begin_model_choice(model):
    """Collect native model settings before submitting one complete command."""
    with _MODEL_PICKER_LOCK:
        _MODEL_PICKER.clear()
        if CHAT_LANE != "tui":
            deliver_mesh_event("copy_content", tr('모델 변경은 연결된 Grok TUI 세션에서 지원합니다.'))
            return
        try:
            if model not in available_models():
                deliver_mesh_event("copy_content", tr('선택할 수 없는 모델입니다. /model 목록을 다시 확인하세요.'))
                return
            options = available_model_settings(model)
            tui_follow_session_rotation()
            sid = tui_session_id()
            if not sid:
                raise GrokExecError("missing session")
            selection = {"model": model, "session_id": sid, "options": options}
            if len(options["windows"]) > 1:
                _send_model_option_card(selection, "window")
            else:
                selection["window"] = next(iter(options["windows"]), None)
                _advance_model_choice(selection)
        except (GrokExecError, OSError, subprocess.SubprocessError):
            deliver_mesh_event("copy_content", tr('모델 설정 목록을 확인하지 못했습니다. /model로 다시 확인하세요.'))


def _advance_model_choice(selection):
    if selection["options"]["efforts"]:
        _send_model_option_card(selection, "effort")
    else:
        apply_model_choice(selection["model"], context_window=selection["window"],
                           expected_session=selection["session_id"])


def press_model_option(data, message_id):
    with _MODEL_PICKER_LOCK:
        selection = dict(_MODEL_PICKER)
        try:
            token, raw_index = data[len(MODEL_OPTION_CALLBACK_PREFIX):].split(":")
            index = int(raw_index)
            valid = (token == selection.get("token")
                     and str(message_id) == selection.get("message_id")
                     and time.monotonic() - selection["created"] <= MODEL_PICKER_TTL
                     and selection["session_id"] == tui_session_id()
                     and 0 <= index < len(selection["values"]))
        except (ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            return tr('이 모델 선택 카드는 만료됐습니다. /model로 다시 선택하세요.')
        _MODEL_PICKER.clear()  # Consume before a send or native submission, including failures.
        close_question_card(selection.get("message_id"))
        if selection["stage"] == "model":
            begin_model_choice(selection["values"][index])
        elif selection["stage"] == "window":
            selection["window"] = selection["values"][index]
            _advance_model_choice(selection)
        else:
            apply_model_choice(selection["model"], context_window=selection["window"],
                               effort=selection["values"][index], expected_session=selection["session_id"])
        return ""


_ANSI_CSI_RE = re.compile(r"\x1b\[([0-9;]*)([A-Za-z])")


def _strip_ansi(text):
    return _ANSI_CSI_RE.sub("", text or "")


def _sgr_italic(params, italic):
    """SGR 3은 제안 문구(ghost)다. 38;2/48;2 색은 기울임이 아니다."""
    codes = []
    for part in (params or "0").split(";"):
        if part == "":
            codes.append(0)
            continue
        try:
            codes.append(int(part))
        except ValueError:
            return italic
    index = 0
    while index < len(codes):
        code = codes[index]
        if code == 0:
            italic = False
        elif code == 3:
            italic = True
        elif code == 23:
            italic = False
        elif code in (38, 48) and index + 1 < len(codes):
            mode = codes[index + 1]
            if mode == 2 and index + 4 < len(codes):
                index += 4
            elif mode == 5 and index + 2 < len(codes):
                index += 2
        index += 1
    return italic


def _composer_parts(raw_line):
    """Composer box → (typed text, italic suggestion). Not a box → None."""
    if not re.match(r"\s*│\s*❯", _strip_ansi(raw_line)):
        return None
    italic = False
    started = False
    typed = []
    ghost = []
    index = 0
    while index < len(raw_line):
        if raw_line.startswith("\x1b[", index):
            match = _ANSI_CSI_RE.match(raw_line, index)
            if not match:
                index += 1
                continue
            if match.group(2) == "m":
                italic = _sgr_italic(match.group(1), italic)
            index = match.end()
            continue
        char = raw_line[index]
        index += 1
        if not started:
            if char == "❯":
                started = True
            continue
        if char == "│":
            break
        (ghost if italic else typed).append(char)
    return ("".join(typed).strip(), "".join(ghost).strip())


# 입력칸을 실제로 찍어 맞춰 본 grok 판. 버전이 달라지면 입력칸을 다시 찍어 이 값을 갱신한다.
# 이 판의 실캡처 표본 tests/fixtures/grok_<판>_composer_{empty,draft}.ansi 가 있어야 시험이 통과한다.
# 1.0.41(macOS 노드 2026-09-23) = 기울임 제안 표본. 1.0.87(제어 노드 2026-11-16) = 빈 칸·초안 표본.
# 1.0.87 은 설정 「Prompt suggestions」 On·GROK_PROMPT_SUGGESTIONS=1 로 세 번 답을 받아도 제안 글을 띄우지 않았다.
# 제어 노드 그록 기록에도 11/07(1.0.66)부터 제안 줄이 0건이다. 그래서 제안 표본은 1.0.41 것을 그대로 쓴다.
# 제안 글이 다시 뜨면 그 화면을 찍어 표본을 더한다 (T-261116-018).
SUGGESTION_CAPTURE_GROK_VERSION = "1.0.87"


def _footer_accepts_suggestion(lines, box_index):
    """입력칸 아래 바닥에 accept suggestion 이 있으면 그 글은 아직 수락 전 제안이다."""
    footer = "\n".join(_strip_ansi(line) for line in lines[box_index + 1 :])
    return "accept suggestion" in footer


def model_composer_state():
    """empty | ghost | draft | unknown.

    제안은 기울임(SGR 3)이거나, 기울임이 빠져도 바닥이 accept suggestion 이면 제안이다.
    사람이 친 글과 기울임 제안이 같이 있으면 초안이다. `-e` 없는 캡처는 제안을
    초안으로 본다 (macOS 노드 2026-09-23).
    """
    proc = _tmux("capture-pane", "-e", "-p", "-J", "-t", TMUX_PANE)
    if proc.returncode:
        return "unknown"
    lines = (proc.stdout or "").splitlines()
    for index in range(len(lines) - 1, -1, -1):
        parts = _composer_parts(lines[index])
        if parts is None:
            continue
        nxt = _strip_ansi(lines[index + 1]) if index + 1 < len(lines) else ""
        if not nxt.lstrip().startswith("╰"):
            return "unknown"
        typed, ghost = parts
        accepts = _footer_accepts_suggestion(lines, index)
        if typed and ghost:
            return "draft"
        if typed and not accepts:
            return "draft"
        if ghost or accepts:
            return "ghost"
        return "empty"
    return "unknown"


def model_composer_empty():
    """제어 명령을 넣어도 되는 칸. 제안만 있는 칸은 비어 있다."""
    return model_composer_state() in ("empty", "ghost")


def control_dismiss_suggestion():
    """Caller holds GROK_LOCK and has verified an idle session. No draft clear."""
    if model_composer_state() != 'ghost':
        return
    _tmux('send-keys', '-t', TMUX_PANE, 'Escape')
    time.sleep(TUI_SUBMIT_DELAY)


def suggestion_fixture_version_note():
    """설치된 grok이 표본 버전과 다르면 한 줄. 모델 변경 자체는 막지 않는다."""
    try:
        proc = subprocess.run(
            [GROK_BIN, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            env=grok_child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if SUGGESTION_CAPTURE_GROK_VERSION in text:
        return ""
    shown = text.replace("\n", " ")[:80] or "미확인"
    return (
        f"grok-bridge[{NAME}] 제안 표본은 grok {SUGGESTION_CAPTURE_GROK_VERSION} 화면이다. "
        f"지금 버전은 {shown}. 입력칸 제안을 다시 찍어 표본을 갱신하세요."
    )


def handle_model_command(text):
    parts = text.split(maxsplit=1)
    if len(parts) == 2:
        begin_model_choice(parts[1].strip())
        return
    with _MODEL_PICKER_LOCK:
        _MODEL_PICKER.clear()
        try:
            models = available_models()
            tui_follow_session_rotation()
            _send_model_option_card({"models": models, "session_id": tui_session_id()}, "model")
        except (GrokExecError, OSError, subprocess.SubprocessError):
            deliver_mesh_event("copy_content", tr('모델 목록 조회 실패. 잠시 후 /model로 다시 확인하세요.'))


def _model_now(settings):
    """지금 모델을 읽은 만큼만 적는다. 모르는 값은 적지 않는다."""
    known = [_model_window_label(settings["context_window"])] if settings.get("context_window") else []
    known += [settings["reasoning_effort"]] if settings.get("reasoning_effort") else []
    known += ["Fast"] if settings.get("fast") else []
    return settings["current_model_id"] + (f" ({', '.join(known)})" if known else "")


def _model_change_unconfirmed(command, before):
    """요청한 설정이 제때 확인되지 않았다. 남은 명령을 치우고, 본 것만 적은 글을 돌려준다. 키를 더 고르지 않는다.

    그록이 더 고르라고 물으면 명령이 입력칸에 남는다. 그대로 두면 다음 /model 이 모두 거절된다.
    """
    def left():
        return composer_text(_tui_submit_screen()) == _BLANKS.sub("", command)

    lines = []
    asks = left()
    if asks:  # our command is still typed
        _tui_clear_composer()
        lines.append(tr('모델을 바꾸지 못했습니다. 컴퓨터에서 골라 주세요.'))
        if left():
            lines.append(tr('입력칸에 /model 명령이 남아 있습니다. 컴퓨터에서 지워 주세요.'))
    now = _session_model_settings()
    if not now:
        return "\n".join(lines) or tr('모델 변경 결과 미확인. 자동 재전송하지 않았습니다. /model로 현재 상태를 확인하세요.')
    if not asks:
        lines.append(tr('모델이 안 바뀌었습니다.') if now == before else tr('요청한 설정대로 바뀐 것을 확인하지 못했습니다.'))
    return "\n".join(lines + [tr('지금 모델은 {now}입니다.', now=_model_now(now))])


def apply_model_choice(model, *, context_window=None, effort=None, expected_session=None):
    """Model control has no assistant turn/history answer; verify CLI metadata instead."""
    # A fresh, session-bound human picker may change settings without resuming
    # inference. Unbound calls and all queued/machine work keep the clear wait.
    if is_awaiting_human() and expected_session is None:
        deliver_mesh_event("copy_content", tr('클리어 뒤 대기 중입니다. 먼저 대화를 재개하세요.'))
        return
    if CHAT_LANE != "tui":
        deliver_mesh_event("copy_content", tr('모델 변경은 연결된 Grok TUI 세션에서 지원합니다.'))
        return
    try:
        if model not in available_models():
            deliver_mesh_event("copy_content", tr('선택할 수 없는 모델입니다. /model 목록을 다시 확인하세요.'))
            return
        try:
            options = available_model_settings(model)
        except GrokExecError:
            if context_window is not None or effort is not None:
                raise
            options = {}
        fast = bool(options.get("fast"))
        if context_window is not None or effort is not None:
            if ((context_window is not None and context_window not in options["windows"])
                    or (effort is not None and effort not in options["efforts"])):
                raise GrokExecError("settings no longer available")
    except (GrokExecError, OSError, subprocess.SubprocessError):
        deliver_mesh_event("copy_content", tr('모델 목록 조회 실패로 변경하지 않았습니다.'))
        return
    if _TUI_JOB_ACTIVE.is_set() or not JOBS.empty() or not GROK_LOCK.acquire(blocking=False):
        deliver_mesh_event("copy_content", tr('작업 중입니다. 끝난 뒤 모델을 선택하세요.'))
        return
    try:
        tui_follow_session_rotation()
        if expected_session is not None and tui_session_id() != expected_session:
            deliver_mesh_event("copy_content", tr('이 모델 선택 카드는 만료됐습니다. /model로 다시 선택하세요.'))
            return
        if not tui_session_alive() or not _tui_repl_idle_probe():
            deliver_mesh_event("copy_content", tr('터미널이 대기 상태가 아니거나 작성 중인 입력이 있습니다. 변경하지 않았습니다.'))
            return
        # Esc 한 번만. 두 번은 빈 칸에서 rewind 를 연다 (T-260823-046 와 같은 이유).
        state = model_composer_state()
        if state == "ghost":
            _tmux("send-keys", "-t", TMUX_PANE, "Escape")
            time.sleep(TUI_SUBMIT_DELAY)
            state = model_composer_state()
        if state != "empty":
            deliver_mesh_event("copy_content", tr('터미널이 대기 상태가 아니거나 작성 중인 입력이 있습니다. 변경하지 않았습니다.'))
            return
        if (context_window is None and effort is None and current_tui_model() == model
                and (not fast or current_tui_model_settings().get("fast") is False)):
            deliver_mesh_event("copy_content", tr('현재 세션은 이미 {v0}입니다.', v0=model))
            return
        # 「빠름」이 있는 모델은 값을 안 적으면 그록이 한 번 더 묻는다. 빠름은 사용량을 더 쓰므로 늘 끈다.
        command = f"/model {model}" + ("[fast=false]" if fast else "")  # standard speed
        if context_window is not None:
            command += f" {context_window}"
        if effort is not None:
            command += f" {effort}"
        def before_submit(sid, _path, _baseline):
            if expected_session is not None and sid != expected_session:
                raise GrokExecError("session changed before model submission")
        kwargs = {"before_submit": before_submit} if expected_session is not None else {}
        before = _session_model_settings()
        detailed = context_window is not None or effort is not None or fast
        _tui_paste(command, confirm_submit=False, clear_composer=False, **kwargs)
        deadline = time.monotonic() + MODEL_VERIFY_TIMEOUT
        while True:
            settings = current_tui_model_settings() if detailed else {}
            if (current_tui_model() == model
                    and (expected_session is None or tui_session_id() == expected_session)
                    and (context_window is None or settings.get("context_window") == context_window)
                    and (effort is None or settings.get("reasoning_effort") == effort)
                    and (not fast or settings.get("fast") is False)
                    and (not detailed or model_composer_state() in ("empty", "ghost"))):
                if context_window is not None or effort is not None:
                    body = tr('모델 설정 확인: {model}\n컨텍스트: {window}\neffort: {effort}',
                              model=model, window=_model_window_label(context_window), effort=effort or "—")
                else:
                    body = tr('모델 변경 확인: {v0}\nCLI 기본 모델도 함께 변경됩니다.', v0=model)
                if fast:
                    body += "\n" + tr('빠름(Fast): 끔')
                deliver_mesh_event("copy_content", body)
                return
            if time.monotonic() >= deadline:
                deliver_mesh_event("copy_content", _model_change_unconfirmed(command, before))
                return
            time.sleep(0.1)
    except (GrokExecError, OSError, subprocess.SubprocessError):
        deliver_mesh_event("copy_content", tr('모델 변경 결과 미확인. 터미널 상태를 확인하세요.'))
    finally:
        GROK_LOCK.release()


# ── 그록의 질문·도구 허가에 텔레그램 단추로 답하기 (T-261224-114) ────────────────
# 그록이 질문 카드나 도구 허가 카드를 띄우면 그 내용과 보기 단추를 텔레그램에 한 장 보내고,
# 누른 단추의 숫자 키 하나를 그록 창에 넣는다. 카드 읽기는 합친 판(unified bridge)의 그록
# 화면 읽기와 같은 모양이다(그록 2.0.25 실물 화면). 합친 판과 달리 저장 파일은 읽지 않고 화면만 본다.
#   1. 키를 넣기 바로 전에 화면을 다시 읽는다. 텔레그램에 보낸 그 카드가 아니면 넣지 않는다.
#   2. 「항상 허락」 줄은 읽지 않는다. 단추는 「이번 한 번 허락」과 「거절」뿐이다.
#   3. 명령이 잘려 보이거나, 무엇을 고치는지 화면에서 알 수 없으면 허락 단추를 만들지 않는다.
#      낮은 창의 긴 명령은 제목 줄(›)이 안 보인다. 그때도 잘린 명령이다(_ask_cut_permit_card).
#   4. 여러 개를 고르는 질문과 직접 쓰는 답은 컴퓨터에서 답한다.
#   5. 창이 스크롤돼 있으면(copy-mode) tmux 가 키를 그록에 주지 않는다. 넣지 않고 단추를 살려 둔다.
#   6. 키를 넣지 않고 닫은 카드도 같은 질문이 계속 떠 있으면 잠시 뒤 새 카드로 한 번 다시 묻는다.
#   7. 카드가 떠 있는 동안 텔레그램 글은 창에 넣지 않는다(maybe_busy_inject_telegram, _tui_stop_if_card).
#      끄는 값과 상관없다. 글은 카드가 닫힌 뒤에 들어간다(_hold_until_card_closes).
# 끄기: GRB_QUESTION_BUTTONS=0. 꺼 두면 단추를 위한 화면 읽기도 하지 않는다.
QUESTION_BUTTONS = bool_env("GRB_QUESTION_BUTTONS", True)
QUESTION_BUTTONS_INTERVAL = float_env("GRB_QUESTION_BUTTONS_INTERVAL", 2.0)
# 답을 넣은 뒤 이 시간이 지나도 같은 카드가 그대로면 새 카드로 다시 묻는다.
QUESTION_BUTTONS_SETTLE_SEC = float_env("GRB_QUESTION_BUTTONS_SETTLE_SEC", 3.0)
QUESTION_CALLBACK_PREFIX = "grb-ask:"
_ASK_MISS_TICKS = 2  # 화면을 다시 그리는 한 틱은 카드가 사라진 것으로 보지 않는다
# 못 간 것이 확실한 발신만 다시 보낸다. 갔는지 모르는 발신을 다시 보내면 같은 질문이 두 장 간다.
_ASK_SEND_FAILED = frozenset({"failed", "flood_cooldown", "budget_exhausted"})
_ASK_RESEND_SEC = 30.0
_ASK_RESEND_MAX = 3
_ASK_SUBJECT_MAX = 1500  # 이보다 긴 명령은 텔레그램에서 다 보기 어렵다
_ASK_LOCK = threading.RLock()
_ASK_CARD = None  # 텔레그램에 보낸 카드 하나
_ASK_SEEN = None  # 바로 앞 틱에 본 카드
_ASK_MISSES = 0

# 카드. 줄마다 앞에 ┃ 가 있고, 바로 밑의 한 줄이 지금 듣는 키를 알려 준다.
_ASK_ROW = re.compile(r"\s*┃(.*)")
_ASK_CHOICE = re.compile(r"  (\d|[a-z]) ([(\[])(.)[)\]] (.*)")
_ASK_COUNT = re.compile(r"  (?:\[(\d+)/(\d+)\] )?↑/↓ navigate\b")
_ASK_PERMIT = re.compile(r"  (\d| ) \((.)\) (.*)")
_ASK_COMMAND = re.compile(r"  [│┆] ?(.*)")
_ASK_PERMIT_KEYS = re.compile(r"(?:(\d)/(\d):select|Tab:permission)\b")  # 허가 카드 바로 밑의 안내 줄
_ASK_FREEFORM, _ASK_FREEFORM_HINT = "z", "Type your answer here"
_ASK_CUT = "… Ctrl+F to expand"
# 카드가 떠 있는가 — 합친 판의 그록 화면 읽기와 같은 판정이다. 온전히 못 읽은 카드도 잡는다.
_ASK_ASKING = re.compile(r"^\W*waiting (?:on|for) answers\b", re.IGNORECASE | re.MULTILINE)
_ASK_APPROVAL = re.compile(r"^\s*┃\s*(?:\d\s*)?\(.\) No, reject\b", re.MULTILINE)  # 도구 허가 카드의 보기 하나
_ASK_LIVE_LINES = 16  # 위쪽은 지난 대화다
_ASK_ALLOW_ONCE = ("Yes, proceed", "Yes", "Yes, allow once")  # 이번 한 번만 허락하는 보기
_ASK_REJECT = "No, reject"
_ASK_SUBJECTS = (
    ("edit", re.compile(r"Allow Edit to (.+)\?")),
    ("delete", re.compile(r"Allow Delete (.+)\?")),
    ("fetch", re.compile(r"Allow Fetch: (.+)\?")),
)
# 요금·결제 뜻이 있는 질문. 폰에서 잘못 누르면 돈이 들 수 있으므로 단추를 만들지 않는다 (T-261225-107).
_ASK_MONEY = re.compile(
    r"\b(?:pric(?:e|es|ed|ing)|billing|billed|spend(?:ing)?|(?:usage|spend|limit) (?:limit|cap|increase)|(?:increase|raise) (?:\w+ ){0,2}limit|"
    r"on-demand|overages?|upgrad(?:e|es|ing)|buy(?:ing)?|purchas(?:e|es|ing)|pay(?:ing|ment|ments)?|paid|charg(?:e|es|ed|ing)|"
    r"costs?|fees?|credits?|checkout|trial|subscribe|subscriptions?|supergrok)\b|[$₩€]\s?\d|"
    # 사용량 한도 카드의 표시. 단추 이름은 서버가 바꿀 수 있어서 제목, 늘 있는 보기, 계정 쪽 주소로도 알아본다.
    r"\bResubmit the last prompt\b|\b(?:hit|reached) (?:your|the) (?:[\w-]+ ){0,4}(?:limit|cap)\b|\bout of (?:[\w-]+ )?usage\b|"
    r"\b(?:cursor|grok)\.com\b|"
    r"결제|요금|구매|유료|충전|구독|비용|과금|청구|가격|체험|한도", re.IGNORECASE)
# 새 문구는 여기 둔다 (영어, 한국어).
_ASK_TEXT = {
    "permit": ("Grok asks to use a tool this one time.", "그록이 도구를 이번 한 번 써도 되는지 물어봐요."),
    "command": ("Command", "명령"),
    "edit": ("File to edit", "고칠 파일"),
    "delete": ("File to delete", "지울 파일"),
    "fetch": ("Web address to read", "읽을 웹 주소"),
    "allow": ("Allow once", "이번 한 번 허락"),
    "deny": ("Deny", "거절"),
    "deny_only": (
        "Telegram cannot show all of this request, so only Deny is here. To allow it, check the computer screen.",
        "텔레그램에서 내용을 다 볼 수 없어서 거절 단추만 있어요. 허락은 컴퓨터 화면에서 확인하고 해 주세요.",
    ),
    "multi": ("This question takes several answers. Answer it on the computer.",
              "여러 개를 고르는 질문이에요. 컴퓨터에서 답해 주세요."),
    "money": ("One of the choices may cost money, so no buttons were sent. Answer it on the computer.",
              "돈이 들 수 있는 선택이 있어서 단추를 보내지 않았어요. 컴퓨터에서 답해 주세요."),
    "freeform": ("To write your own answer, use the computer.", "직접 쓰는 답은 컴퓨터에서 적어 주세요."),
    "sent": ("Entered: {label}", "답을 넣었어요: {label}"),
    "stale": ("This question has already passed. Nothing was entered.", "이미 지나간 질문이에요. 답을 넣지 않았어요."),
    "unfocused": ("The computer has something else selected, so nothing was entered. Answer on the computer.",
                  "컴퓨터에서 질문 밖의 다른 곳을 고른 상태라 답을 넣지 않았어요. 컴퓨터에서 답해 주세요."),
    "in_use": ("An answer is being typed on the computer, so nothing was entered. Answer there.",
               "컴퓨터에서 답을 적는 중이라 넣지 않았어요. 컴퓨터에서 답해 주세요."),
    "unreadable": ("Could not read the Grok screen, so nothing was entered. Try again in a moment.",
                   "그록 화면을 읽지 못해 답을 넣지 않았어요. 잠시 뒤 다시 눌러 주세요."),
    "uncertain": ("Could not confirm the answer went in. Check the computer screen before answering again.",
                  "답이 들어갔는지 확인하지 못했어요. 다시 답하기 전에 컴퓨터 화면을 확인해 주세요."),
    "scrolled": ("Your answer was not entered, because the window on the computer is scrolled up. "
                 "Scroll it to the bottom, then press again.",
                 "컴퓨터에서 창을 위로 올려 둬서 답을 넣지 못했어요. 창을 맨 아래로 내린 뒤 다시 눌러 주세요."),
    "held": ("Grok is waiting on a card. Please answer the card first. Your message goes in after the card closes.",
             "그록이 카드의 답을 기다리고 있어요. 카드에 먼저 답해 주세요. 보낸 글은 카드가 닫히면 넣을게요."),
    "held_unreadable": ("Could not read the Grok screen, so your message is waiting. It goes in once the screen can be read.",
                        "그록 화면을 읽지 못해 보낸 글이 기다리고 있어요. 화면이 읽히면 넣을게요."),
    "waiting": ("Waiting for the card to be answered.", "카드의 답을 기다리는 중이에요."),
    "pending": ("This card is still being sent. Press again in a moment.",
                "카드를 보내는 중이에요. 잠시 뒤 다시 눌러 주세요."),
}


def _ask_tr(key, **values):
    english, korean = _ASK_TEXT[key]
    text = korean if getattr(LANGUAGE, "code", "en") == "ko" else english
    return text.format(**values) if values else text


def read_ask_card(captured):
    """화면 맨 아래의 질문 카드나 허가 카드. 하나라도 모르는 모양이면 None."""
    shown = []
    for line in (captured or "").splitlines():
        line = _strip_ansi(line).replace("\u00a0", " ").rstrip()
        if line.strip():
            shown.append(line)
    if len(shown) < 2 or _ASK_ROW.match(shown[-1]) or not _ASK_ROW.match(shown[-2]):
        return None
    keys = shown[-1].strip()
    start = len(shown) - 1
    while start and _ASK_ROW.match(shown[start - 1]):
        start -= 1
    rows = [_ASK_ROW.match(line).group(1).rstrip() for line in shown[start:-1]]
    if any(row.startswith("  ›  ") for row in rows):
        return _ask_permit_card(rows, keys)
    return _ask_question_card(rows, keys) or _ask_cut_permit_card(rows, keys)


def ask_card_on_screen(captured):
    """질문 카드나 도구 허가 카드가 떠 있는가. 온전히 못 읽은 카드도 센다."""
    shown = [line for line in (_strip_ansi(raw).replace("\u00a0", " ").rstrip()
                               for raw in (captured or "").splitlines()) if line.strip()]
    live = "\n".join(shown[-_ASK_LIVE_LINES:])
    return bool(_ASK_ASKING.search(live) or _ASK_APPROVAL.search(live)) or read_ask_card(captured) is not None


def _ask_card_blocks_text():
    """지금 창에 글을 넣으면 안 되는가. 화면을 못 읽으면 넣지 않는 쪽이다.

    하나만 예외다: tmux 세션이 아예 없어서 못 읽은 것이면 카드도 없다. 그때는 막지 않고
    이 막음이 생기기 전과 같은 길로 보낸다 (T-261224-114 검수 r2).
    """
    try:
        proc = _tmux("capture-pane", "-p", "-t", TMUX_PANE)
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 카드 확인용 화면 읽기 실패: {exc}", file=sys.stderr)
        return True
    if getattr(proc, "returncode", 0):
        return tui_session_alive()  # ask capture failed
    blocked = ask_card_on_screen(getattr(proc, "stdout", "") or "")
    if not blocked:
        _CARD_TOLD.clear()  # 다음에 뜨는 카드는 다시 알린다
    return blocked


# 「카드에 먼저 답해 주세요」를 이미 보낸 카드. 같은 카드에는 한 번만 보낸다 (T-261225-034).
_CARD_TOLD = {}
# 카드가 닫히기를 기다렸다가 넣는 첫 글이다.
_CARD_WAITED = threading.Event()
_CARD_HOLD_POLL_SEC = 1.0
_CARD_HOLD_BEAT_SEC = 60.0


def _tell_card_first():
    """막힌 글이 있다고 알린다. 카드가 그 사이 닫혔으면 알리지 않는다."""
    try:
        proc = _tmux("capture-pane", "-p", "-t", TMUX_PANE)
        unread = bool(getattr(proc, "returncode", 0))
        screen = "" if unread else getattr(proc, "stdout", "") or ""
        if not unread and (not ask_card_on_screen(screen) or composer_text(screen) is not None):
            return
        card = read_ask_card(screen)
        mark = _ask_print(card) if card else unread
        with _ASK_LOCK:
            if mark in _CARD_TOLD:
                return
            _CARD_TOLD[mark] = True
        deliver_mesh_event("copy_content", _ask_tr("held_unreadable" if unread else "held"))
    except Exception as exc:  # noqa: BLE001 — 안내를 못 보내도 글은 기다린다
        print(f"{TUI_LOG_KEY} 카드 먼저 안내 실패: {exc}", file=sys.stderr)


class _CardWatch:
    """글이 기다리는 동안 카드가 바뀌면 그 카드에도 안내를 한 번 보낸다 (T-261225-089).

    기다리는 고리가 돌 때마다 look() 을 부른다. 두 번 이어서 같은 모양으로 읽힌 카드만 센다. 카드가
    두 번 이어서 안 보이면 닫힌 것이다. 그 뒤에 뜬 카드는 모양이 같아도 새 카드다.
    """

    def __init__(self):
        self.seen, self.told, self.misses = None, set(), 0

    def look(self):
        try:
            proc = _tmux("capture-pane", "-p", "-t", TMUX_PANE)
            if getattr(proc, "returncode", 1):
                return
            screen = proc.stdout or ""
            if not ask_card_on_screen(screen) or composer_text(screen) is not None:
                self.seen = None
                self.misses += 1
                if self.misses == _ASK_MISS_TICKS:
                    self.told.clear()
                    _CARD_TOLD.clear()
                return
            self.misses = 0
            card = read_ask_card(screen)
            mark = _ask_print(card) if card else None  # 온전히 못 읽은 카드는 바뀐 것인지 알 수 없다
            stable, self.seen = mark is not None and self.seen == mark, mark
            if stable and mark not in self.told:  # next card
                self.told.add(mark)
                _tell_card_first()  # 이미 알린 카드면 보내지 않는다
        except Exception as exc:  # noqa: BLE001 — 안내를 못 보내도 글은 기다린다
            print(f"{TUI_LOG_KEY} 바뀐 카드 안내 실패: {exc}", file=sys.stderr)


def _telegram_text_in_line():
    """창에 아직 못 들어가고 줄을 선 텔레그램 글이 있는가. 이미 들어간 글의 회수 잡은 세지 않는다."""
    with JOBS.mutex:
        jobs = list(JOBS.queue)
    return any(job[0] == "telegram" and (len(job) < 3 or job[2].get("kind") != "injected_harvest") for job in jobs)


def _hold_until_card_closes():
    """막힌 글을 든 채 카드가 닫히기를 기다린다. /clear 가 오면 대기열의 글처럼 버린다.

    기다리는 동안 이 글은 「도는 잡」이 아니다. 그래야 컴퓨터에서 시작한 턴이 계속 폰에 보이고, 뒤에 온
    글이 앞질러 들어가지 않고 줄을 선다.
    """
    _TUI_RESET.clear()
    active = _TUI_JOB_ACTIVE.is_set()
    _TUI_JOB_ACTIVE.clear()
    print(f"{TUI_LOG_KEY} 그록 카드가 떠 있음 — 글이 기다린다", file=sys.stderr)
    _tell_card_first()
    card_watch = _CardWatch()
    misses, beat = 0, time.monotonic()
    try:
        # 카드를 다시 그리는 한 장면은 닫힌 것으로 보지 않는다.
        while misses < _ASK_MISS_TICKS:
            time.sleep(_CARD_HOLD_POLL_SEC)
            if _TUI_RESET.is_set():
                raise GrokExecError("/clear 로 레인을 되세웠다")
            misses = 0 if _tui_card_takes_keys() else misses + 1
            card_watch.look()
            if time.monotonic() - beat >= _CARD_HOLD_BEAT_SEC:
                beat = time.monotonic()
                health_mark(last_job_started_at=time.time())  # 워커는 살아 있다. 멈춤 경보를 울리지 않게 한다
    finally:
        if active:
            _TUI_JOB_ACTIVE.set()
    _CARD_WAITED.set()


def _ask_window_mode():
    """tmux 의 #{pane_in_mode}. "0" 이 아니면 스크롤된 창이라 키가 그록에 가지 않는다. 못 읽으면 None."""
    try:
        proc = _tmux("display-message", "-p", "-t", TMUX_PANE, "#{pane_in_mode}")
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 질문 단추 창 상태 읽기 실패: {exc}", file=sys.stderr)
        return None
    value = "" if getattr(proc, "returncode", 1) else (proc.stdout or "").strip()
    return value if value.isdigit() else None


def _ask_send_failed(mesh_result):
    """못 간 것이 확실한가. 결과가 없거나 섞였으면 갔는지 모르는 것이다."""
    deliveries = (mesh_result or {}).get("deliveries") or []
    results = [item.get("result") for item in deliveries
               if isinstance(item, dict) and item.get("surface") == SUGGESTED_SURFACE]
    return bool(results) and all(result in _ASK_SEND_FAILED for result in results)


def _ask_question_card(rows, keys):
    counts = [number for number, row in enumerate(rows) if _ASK_COUNT.match(row)]
    if len(counts) != 1:
        return None
    title, choices, boxes = [], [], set()  # choices = [키, 고른 표시, 이름]. 하나만 고르면 ( ), 여러 개면 [ ]
    for row in rows[:counts[0]]:
        found = _ASK_CHOICE.fullmatch(row)
        if found:
            choices.append([found.group(1), found.group(3), found.group(4)])
            boxes.add(found.group(2))
        elif not row.strip():
            continue
        elif choices and row.startswith(" " * 8):  # 긴 이름의 다음 줄
            choices[-1][2] += " " + row.strip()
        elif choices:
            return None
        else:
            title.append(row.strip())
    last = choices[-1] if choices and choices[-1][0] == _ASK_FREEFORM else None
    options = choices[:-1] if last else choices
    marks = {mark for _, mark, _ in choices}
    if not title or not options or len(boxes) != 1 or not marks <= set(" ○●xX✔"):
        return None
    if [key for key, _, _ in options] != [str(number) for number in range(1, len(options) + 1)]:
        return None  # 숫자 키로 고를 수 없는 보기가 있다
    typed = last[2] if last else ""
    typing = typed.startswith("❯")
    count = _ASK_COUNT.match(rows[counts[0]])
    return {
        "kind": "question",
        "title": " ".join(title),
        "labels": tuple(label for _, _, label in options),
        "multi": boxes == {"["},
        "number": int(count.group(1) or 1),
        "count": int(count.group(2) or 1),
        "freeform": last is not None,
        "typing": typing,
        "typed": "" if typed == _ASK_FREEFORM_HINT else typed.lstrip("❯").strip(),
        "focused": keys.startswith("Enter:submit") if typing else keys.startswith("Tab:next answer"),
    }


def _ask_permit_card(rows, keys):
    title, command, allow, reject = [], [], [], []
    for row in rows:
        choice, part = _ASK_PERMIT.fullmatch(row), _ASK_COMMAND.fullmatch(row)
        if choice:
            label = choice.group(3)
            if label in _ASK_ALLOW_ONCE:
                allow.append(choice.group(1))
            elif label.startswith(_ASK_REJECT):
                reject.append(choice.group(1))
        elif allow or reject:
            continue
        elif part:
            command.append(part.group(1))
        elif row.startswith("  ›  "):
            title = [row[5:].strip()]
        elif title and not command and row.startswith(" " * 5):
            title.append(row.strip())
    if len(allow) != 1 or len(reject) != 1 or not (allow[0] + reject[0]).isdigit():
        return None
    what, subject = "command", "\n".join(command)
    if not command:
        found = [(name, match.group(1)) for name, match in
                 ((name, pattern.fullmatch("".join(title))) for name, pattern in _ASK_SUBJECTS) if match]
        what, subject = found[0] if found else ("", "")
    return {
        "kind": "permit",
        "what": what,
        "subject": subject,
        "title": " ".join(title),
        "allow": allow[0],
        "reject": reject[0],
        "clipped": any(row.strip() == _ASK_CUT for row in rows),
        "focused": re.match(r"\d+/\d+:select\b", keys) is not None,
    }


def _ask_cut_permit_card(rows, keys):
    """제목 줄이 안 보이는 허가 카드. 보기 줄과 안내 줄이 모두 허가 카드의 것일 때만 읽는다 (T-261225-089).

    80x24 창에 긴 명령이 뜨면 제목 줄이 화면에 없다(2.0.25 실물 화면). 위쪽이 얼마나 가려졌는지 알 수
    없으므로 언제나 잘린 명령으로 다룬다. 그래서 단추는 「거절」 하나다.
    """
    hint = _ASK_PERMIT_KEYS.match(keys)
    if not hint or any(_ASK_COUNT.match(row) for row in rows):  # permit hint
        return None
    choices = [_ASK_PERMIT.fullmatch(row) for row in rows]
    first = next((number for number, choice in enumerate(choices) if choice), len(rows))
    if any(row.strip() and not choice for row, choice in zip(rows[first:], choices[first:])):
        return None  # 보기 사이에 모르는 줄이 있다
    numbers = [choice.group(1) for choice in choices if choice and choice.group(1).isdigit()]
    if hint.group(2) and hint.group(2) != max(numbers, default=""):  # permit range
        return None
    card = _ask_permit_card(rows, keys)
    if card is not None:
        card["clipped"] = True  # no title row
    return card


def _ask_print(card):
    """같은 카드인지 가리는 값. 초점이나 쓰는 중인 글처럼 답과 상관없이 바뀌는 것은 뺀다."""
    if card["kind"] == "question":
        return ("question", card["title"], card["labels"], card["multi"], card["number"], card["count"])
    return ("permit", card["what"], card["subject"], card["title"], card["allow"], card["reject"], card["clipped"])


def _ask_plain(text):
    """텔레그램에서 그대로 보이는 글인가. 안 보이는 글자나 낯선 빈칸이 있거나 너무 길면 컴퓨터에서 보고 정한다."""
    if not text or len(text) > _ASK_SUBJECT_MAX:
        return False
    return not any(ch not in "\n " and unicodedata.category(ch)[0] in "CZ" for ch in text)


def _ask_message(card, token):
    """(본문, 단추 줄들, 단추 값 → 넣을 키, 단추 값 → 이름)."""
    rows, keys, names, notes = [], {}, {}, []

    def button(text, value, key):
        keys[value], names[value] = key, text
        return {"text": text[:60], "callback_data": f"{QUESTION_CALLBACK_PREFIX}{token}:{value}"}

    if card["kind"] == "question":
        head = card["title"] + (" (%d/%d)" % (card["number"], card["count"]) if card["count"] > 1 else "")
        listed = ["%d. %s" % (number, label) for number, label in enumerate(card["labels"], 1)]
        body = "\n".join([head, ""] + listed)
        if _ASK_MONEY.search(" ".join((card["title"],) + card["labels"])):  # may cost money
            notes.append(_ask_tr("money"))
        elif card["multi"]:
            notes.append(_ask_tr("multi"))
        else:
            # 하나만 고르는 질문에서는 숫자 키가 바로 고르고 넘긴다.
            rows = [[button(text, str(number), str(number))] for number, text in enumerate(listed, 1)]
            if card["freeform"]:
                notes.append(_ask_tr("freeform"))
    else:
        what = card["what"]
        shown = card["subject"] or card["title"]
        if len(shown) > _ASK_SUBJECT_MAX:
            shown = shown[:_ASK_SUBJECT_MAX] + "…"  # 카드 한 장에 담는다. 이때는 아래에서 허락 단추도 빠진다
        body = (_ask_tr("permit") + "\n\n" + (_ask_tr(what) + ":\n" if what else "") + shown).rstrip()
        whole = what in ("command", "delete", "fetch") and not card["clipped"] and _ask_plain(card["subject"])
        row = [button(_ask_tr("allow"), "a", card["allow"])] if whole else []
        if not whole:
            notes.append(_ask_tr("deny_only"))  # 무엇을 하는지 다 모르고 허락하게 하지 않는다
        rows = [row + [button(_ask_tr("deny"), "d", card["reject"])]]
    if notes:
        body += "\n\n" + "\n".join(notes)
    return body, rows, keys, names


def _ask_retire(card):
    """지나간 카드의 단추를 거둔다."""
    with _ASK_LOCK:
        live = bool(card.get("message_id") and card.get("keys") and not card.get("cleared"))
        card["closed"] = card["cleared"] = True
    if live:
        _clear_stop_keyboard(card["message_id"])


def question_buttons_tick():
    """화면을 한 번 본다. 새 카드면 텔레그램에 한 장 보내고, 카드가 사라졌으면 단추를 거둔다. 보냈으면 True."""
    global _ASK_CARD, _ASK_SEEN, _ASK_MISSES
    if not QUESTION_BUTTONS or CHAT_LANE != "tui":  # ask tick
        return False
    proc = _tmux("capture-pane", "-p", "-t", TMUX_PANE)
    if getattr(proc, "returncode", 1):
        return False
    card = read_ask_card(proc.stdout or "")
    mark = _ask_print(card) if card else None
    retire = new = None
    with _ASK_LOCK:
        current = _ASK_CARD
        if mark is None:
            _ASK_SEEN = None
            if current is not None:
                _ASK_MISSES += 1
                if _ASK_MISSES >= _ASK_MISS_TICKS:
                    retire, _ASK_CARD = current, None
        else:
            _ASK_MISSES = 0
            # 두 번 이어서 같은 모양일 때만 보낸다. 그리다 만 화면을 카드로 읽지 않는다.
            stable, _ASK_SEEN = _ASK_SEEN == mark, mark
            resends = 0
            if current is not None and current["print"] == mark:
                # 같은 질문을 두 번 보내지 않는다. 닫힌 카드의 질문이 그대로면 잠시 뒤 새 카드로 다시 묻는다.
                clock = time.monotonic()
                again = current["retry_after"] is not None and clock >= current["retry_after"]
                # 못 간 것이 확실한 카드만, 사이를 두고 몇 번까지 다시 보낸다.
                resend = (current["resend_at"] is not None and clock >= current["resend_at"]
                          and current["resends"] < _ASK_RESEND_MAX)
                send = stable and current["closed"] and (again or resend)
                resends = current["resends"] + 1 if send and not again else 0
            else:
                send = stable
            if send:
                retire = current
                token = uuid.uuid4().hex[:16]
                body, rows, keys, names = _ask_message(card, token)
                _ASK_CARD = new = {
                    "token": token, "print": mark, "keys": keys, "names": names, "message_id": None,
                    "session_id": tui_session_id() or "", "closed": True, "cleared": False, "retry_after": None,
                    "sending": True, "resend_at": None, "resends": resends,
                }
    if retire is not None:
        _ask_retire(retire)
    if new is None:
        return False
    markup = json.dumps({"inline_keyboard": rows}, ensure_ascii=False) if rows else None
    result = None
    try:
        result = deliver_mesh_event("copy_content", body, reply_markup=markup)
    finally:
        mid = _first_sent_message_id(result)
        with _ASK_LOCK:
            # 못 보냈으면 닫힌 채로 둔다. 갔는지 모르면 같은 카드가 떠 있는 동안 다시 보내지 않는다.
            new["sending"] = False
            new["message_id"] = mid
            new["closed"] = not (mid and rows)
            if not mid and _ask_send_failed(result):
                new["resend_at"] = time.monotonic() + _ASK_RESEND_SEC
    return True


def question_buttons_ticker(stop_event=None):
    stop_event = stop_event or threading.Event()
    failures = 0
    while not stop_event.wait(QUESTION_BUTTONS_INTERVAL):
        try:
            question_buttons_tick()
        except Exception as exc:  # noqa: BLE001 — 한 번의 예외로 스레드가 죽으면 그 뒤 질문이 전부 안 간다
            failures += 1
            if failures <= 3:
                print(f"{TUI_LOG_KEY} 질문 단추 틱 실패({failures}): {type(exc).__name__}: {exc}", file=sys.stderr)


def _ask_sender_allowed(callback):
    sender = callback.get("from") if isinstance(callback.get("from"), dict) else {}
    return not sender or str(sender.get("id")) == str(CHAT_ID)  # ask


def press_question_button(data, message_id):
    """누른 단추의 답을 그록 창에 넣는다. 반환 = (status, 안내문).

    확인과 키 넣기를 같은 잠금 안에서 잇는다. 화면의 카드가 텔레그램에 보낸 그 카드일 때만 넣는다.
    넣은 카드는 결과와 상관없이 닫는다 — 나중 누름이 다음 질문의 답이 되지 않게.
    창이 스크롤돼 있거나 카드를 아직 보내는 중이면 넣지 않고 단추를 살려 둔다.
    """
    token, _, value = str(data or "")[len(QUESTION_CALLBACK_PREFIX):].partition(":")
    name = ""
    with _ASK_LOCK:
        card = _ASK_CARD
        held = bool(card and card["token"] == token)
        mine = held and str(card["message_id"]) == str(message_id)
        if held and card["sending"]:
            status = "pending"  # 메시지 번호를 아직 모른다. 단추를 지우지 않는다
        elif not QUESTION_BUTTONS or not mine or card["closed"] or value not in card["keys"]:
            status = "stale"
        elif (tui_session_id() or "") != card["session_id"]:
            status = "stale"
        else:
            try:
                proc = _tmux("capture-pane", "-p", "-t", TMUX_PANE)
            except Exception as exc:  # noqa: BLE001
                print(f"{TUI_LOG_KEY} 질문 단추 화면 읽기 실패: {exc}", file=sys.stderr)
                proc = None
            now = None if getattr(proc, "returncode", 1) else read_ask_card(proc.stdout or "")
            if getattr(proc, "returncode", 1):
                status = "unreadable"
            elif now is None or _ask_print(now) != card["print"]:
                status = "stale"
            elif not now["focused"]:
                status = "unfocused"
            elif now["kind"] == "question" and (now["typing"] or now["typed"]):
                status = "in_use"
            else:
                mode = _ask_window_mode()  # 키를 넣기 바로 전에 본다
                if mode is None:  # ask mode unread
                    status = "unreadable"
                elif mode != "0":  # ask scrolled
                    status = "scrolled"
                else:
                    card["closed"] = True
                    card["retry_after"] = time.monotonic() + QUESTION_BUTTONS_SETTLE_SEC
                    name = card["names"][value]
                    try:
                        sent = _tmux("send-keys", "-t", TMUX_PANE, card["keys"][value])
                        status = "sent" if getattr(sent, "returncode", 1) == 0 else "uncertain"
                    except Exception as exc:  # noqa: BLE001
                        print(f"{TUI_LOG_KEY} 질문 단추 키 실패: {exc}", file=sys.stderr)
                        status = "uncertain"
        if status == "stale" and held and card["retry_after"] is None:
            # 키를 넣지 않고 닫는다. 같은 질문이 계속 떠 있으면 틱이 잠시 뒤 새 카드로 한 번 다시 묻는다.
            card["closed"] = True
            card["retry_after"] = time.monotonic() + QUESTION_BUTTONS_SETTLE_SEC
        retire = card if held and status in ("stale", "sent", "uncertain") else None
    if retire is not None:
        _ask_retire(retire)
    if status == "stale" and not mine:
        _clear_stop_keyboard(message_id)  # 옛 카드나 번호를 모르는 카드에 단추가 남아 있었다
    if status == "sent":
        return status, _ask_tr("sent", label=name[:80])
    return status, _ask_tr(status)


def handle_telegram_callback(callback):
    """추천답변 확인 버튼. 문구를 그대로 다음 입력으로 넣는다."""
    cb = callback if isinstance(callback, dict) else {}
    qid = str(cb.get("id") or "")
    message = cb.get("message") if isinstance(cb.get("message"), dict) else {}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}

    def answer(text=""):
        if not qid:
            return
        params = {"callback_query_id": qid}
        if text:
            params["text"] = text
        tg("answerCallbackQuery", timeout=10, **params)

    if str(chat.get("id")) != str(CHAT_ID):
        answer(tr('이 채팅의 버튼이 아니야'))
        return
    data = str(cb.get("data") or "")
    if data.startswith((MODEL_CALLBACK_PREFIX, MODEL_OPTION_CALLBACK_PREFIX)):
        sender = cb.get("from") if isinstance(cb.get("from"), dict) else {}
        if sender and str(sender.get("id")) != str(CHAT_ID):
            answer(tr('이 채팅의 버튼이 아니야'))
            return
    if data.startswith(MODEL_OPTION_CALLBACK_PREFIX):
        answer(press_model_option(data, message.get("message_id")))
        return
    if data.startswith(MODEL_CALLBACK_PREFIX):
        answer(tr('이 모델 선택 카드는 만료됐습니다. /model로 다시 선택하세요.'))
        return
    if data.startswith(QUESTION_CALLBACK_PREFIX):
        # 누를 때마다 지금 화면과 맞춰 보므로 /clear 뒤의 옛 카드는 여기서 「지나간 질문」이 된다.
        if not _ask_sender_allowed(cb):
            answer(tr("This button is not for this chat."))
            return
        status, text = press_question_button(data, message.get("message_id"))
        print(f"{TUI_LOG_KEY} 질문 단추 {status}", file=sys.stderr)
        answer(text)
        return
    if is_awaiting_human():
        answer(tr('클리어 뒤라 이전 버튼은 안 먹어'))
        return
    if data.startswith(SEND_NOW_CALLBACK_PREFIX):
        token = data[len(SEND_NOW_CALLBACK_PREFIX):]
        status, text = press_send_now(token, message.get("message_id"))
        if status == "sent":
            answer()
        else:
            answer(text)
        return
    if data.startswith(STOP_CALLBACK_PREFIX):
        sender = cb.get("from") if isinstance(cb.get("from"), dict) else {}
        if sender and str(sender.get("id")) != str(CHAT_ID):
            answer(tr("This button is not for this chat."))
            return
        status, text = press_stop(data[len(STOP_CALLBACK_PREFIX):], message.get("message_id"))
        print(f"{TUI_LOG_KEY} 중지 버튼 {status}", file=sys.stderr)
        answer(text)
        return
    if not SUGGESTED_REPLY_CONFIRM:
        answer(tr('확인 버튼이 꺼져 있습니다.'))
        return
    data = str(cb.get("data") or "")
    prefix = f"{SUGGESTED_CALLBACK_PREFIX}:"
    if not data.startswith(prefix):
        answer(tr('알 수 없는 버튼이야'))
        return
    if data == SUGGESTED_DONE_CALLBACK:
        answer()
        return
    phrase, stored_mid = take_suggested_reply(data[len(prefix) :])
    mid = message.get("message_id") or stored_mid
    if not phrase:
        answer()
        mark_suggested_pressed(CHAT_ID, mid)
        return
    answer()
    mark_suggested_pressed(CHAT_ID, mid)
    inbox_spool(cb.get("id"), "telegram", phrase)
    print(f">>> [{NAME}] 텔레그램 grok 확인버튼: {phrase[:80]}", flush=True)
    handle_message_text(phrase, source="telegram")


TG_CHUNK = int_env("GRB_TG_CHUNK", 4096, minimum=1)


def _tg_chunks(text, limit):
    """Telegram caps one message at 4096 characters. Split on line ends when
    a line end is available, so a long answer does not break mid-sentence."""
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        yield remaining[:cut]
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        yield remaining


def deliver_mesh_event(kind, body, *, task_id=None, visibility=None, reply_markup=None, telegram_method=None, message_id=None, telegram_code_entity=None, request_progress=False, reply_to_message_id=None, handoff=False):
    """Send one message straight to the Telegram Bot API.

    The maintainer's internal build routes delivery through a private message
    bus; this public build has no such bus, so delivery is a direct
    `sendMessage` call. The returned dict keeps the delivery-list shape the
    callers read, so nothing downstream has to know which path was taken.

    kind/task_id/visibility are accepted and ignored here - they are routing
    hints for the bus, and there is no bus to route to. reply_markup is
    forwarded on the first chunk only, so a confirm button can sit on the
    first message of a long answer.

    telegram_method="editMessageText" rewrites one existing message instead of
    posting a new one - that is how the progress line updates in place rather
    than stacking a new bubble every minute. An edit is never chunked: a
    message already has a fixed identity, so it is truncated to the API cap.

    telegram_code_entity marks a copy-paste command bubble. The public build
    turns that into a Telegram `pre` entity so the phone shows a copy button.
    """
    payload = str(body or "").strip()
    if not payload:
        return {"deliveries": []}
    if telegram_method == "editMessageText" and message_id:
        # Telegram drops the keyboard when an edit omits reply_markup.
        edit_extra = {"reply_markup": reply_markup} if reply_markup else {}
        res = tg(
            "editMessageText",
            chat_id=CHAT_ID,
            message_id=message_id,
            text=payload[:TG_CHUNK],
            **edit_extra,
        )
        if not res or not res.get("ok"):
            print(f"telegram editMessageText 실패: {res}", file=sys.stderr)
            return {"deliveries": [{"surface": SEND_SURFACE, "result": "failed"}]}
        return {
            "deliveries": [
                {"surface": SEND_SURFACE, "result": "sent", "message_id": message_id}
            ]
        }
    deliveries = []
    first = True
    for chunk in _tg_chunks(payload, TG_CHUNK):
        extra = {}
        if first and reply_to_message_id:
            extra["reply_to_message_id"] = reply_to_message_id
            # Still deliver when the user deleted the message being answered.
            extra["allow_sending_without_reply"] = "true"
        if first and reply_markup:
            extra["reply_markup"] = reply_markup
        if telegram_code_entity:
            extra["entities"] = json.dumps(
                [{"type": "pre", "offset": 0, "length": len(chunk.encode("utf-16-le")) // 2}]
            )
        first = False
        res = tg("sendMessage", chat_id=CHAT_ID, text=chunk, **extra)
        if not res or not res.get("ok"):
            print(f"telegram sendMessage 실패: {res}", file=sys.stderr)
            deliveries.append({"surface": SEND_SURFACE, "result": "failed"})
            continue
        deliveries.append(
            {
                "surface": SEND_SURFACE,
                "result": "sent",
                "message_id": (res.get("result") or {}).get("message_id"),
            }
        )
    return {"deliveries": deliveries}


SEND_SURFACE = "direct"


def _first_sent_message_id(mesh_result, surface=SEND_SURFACE):
    for delivery in (mesh_result or {}).get("deliveries", []):
        if delivery.get("surface") == surface and delivery.get("result") == "sent":
            mid = delivery.get("message_id")
            if isinstance(mid, bool):
                continue
            try:
                if int(mid) > 0:
                    return mid
            except (TypeError, ValueError):
                continue
    return None


# 편집이 「먹었다」로 볼 결과 (T-260824-042). skipped_unchanged 를 실패로 읽으면
#   같은 단계가 이어지는 턴마다 앵커를 버리고 새 말풍선을 띄운다 — 고치려던 증상 그대로다.
#   발신 경로는 변화 없는 편집을 API 호출 전에 접고 이 결과를 돌려준다.
_ANCHOR_EDIT_OK = frozenset({"sent", "skipped_unchanged"})


def _tui_progress_anchor_edit(message_id, text, task_id=None, surface=SEND_SURFACE, reply_markup=None):
    """같은 진행 메시지를 편집한다. 실패해도 새 메시지로 대체하지 않는다."""
    result = deliver_mesh_event(
        "report",
        text,
        task_id=task_id,
        request_progress=True,
        telegram_method="editMessageText",
        message_id=message_id,
        reply_markup=reply_markup,
    )
    for delivery in (result or {}).get("deliveries", []):
        if delivery.get("surface") == surface and delivery.get("result") in _ANCHOR_EDIT_OK:
            return True
    return False


SUGGESTED_SURFACE = SEND_SURFACE
SUGGESTED_SPLIT_LOG_KEY = "grb_suggested_split"
SUGGESTED_OPEN = "<" + "추천답변" + ">"
SUGGESTED_CLOSE = "</" + "추천답변" + ">"


def split_suggested_reply(text):
    """Split a trailing suggestion marker into (body, suggestion).

    Only a marker at the very end of the answer is a suggestion. A marker in
    the middle of the prose is left in the body. The maintainer private
    parser has more repair rules; this public copy only implements the tail
    split. Suggestions stay off unless GRB_SUGGESTED_REPLY_SPLIT=1.
    """
    raw = text or ""
    stripped = raw.rstrip()
    if not stripped.endswith(SUGGESTED_CLOSE):
        return raw, ""
    open_at = stripped.rfind(SUGGESTED_OPEN)
    close_at = stripped.rfind(SUGGESTED_CLOSE)
    if open_at < 0 or close_at < 0 or open_at > close_at:
        return raw, ""
    if stripped[close_at + len(SUGGESTED_CLOSE):].strip():
        return raw, ""
    reply = stripped[open_at + len(SUGGESTED_OPEN):close_at].strip()
    body = stripped[:open_at].rstrip()
    if not reply:
        return raw, ""
    if not SUGGESTED_REPLY_SPLIT:
        return (body if body else ""), ""
    if not body:
        return raw, ""
    return body, reply


def split_copy_content(text):
    """Public build keeps commands in the prose.

    The maintainer build splits copy-paste bubbles with the shared parser
    from the sister bridge. That file is not in this package, so this public
    copy does not split commands.
    """
    return text or "", []


# T-260831-024 — 생성 이미지를 텍스트 경로 대신 sendPhoto 로 보낸다.
# 실사고: 웹툰이 `images/1.jpg` 마크다운만 텔레그램에 착지. 실제 파일은
#   ~/.grok/sessions/<cwd-quote>/<uuid>/images/1.jpg.
# T-260831-024-PHOTO-EXTRACT — mutation-probe 가 이 플래그를 끄면 마크다운 경로가 그대로 새어 나간다.
_GRB_SEND_GENERATED_PHOTOS = True
GENERATED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
GENERATED_IMAGE_MAX_BYTES = int_env("GRB_SEND_PHOTO_MAX_BYTES", 10 * 1024 * 1024, minimum=1)
MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*]\((?P<path>[^)\s]+)\)")
BACKTICK_IMAGE_RE = re.compile(
    r"`(?P<path>images/[^`\s]+\.(?:jpg|jpeg|png|webp|gif))`",
    re.IGNORECASE,
)
BARE_IMAGE_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?P<path>images/[A-Za-z0-9._/-]+\.(?:jpg|jpeg|png|webp|gif))",
    re.IGNORECASE,
)


def _is_under_root(path, root):
    try:
        real = os.path.realpath(path)
        base = os.path.realpath(root)
    except OSError:
        return False
    try:
        return os.path.commonpath([real, base]) == base
    except ValueError:
        return False


def generated_image_search_roots():
    """세션 dir · cwd/images · HOME/images. 홈 전체는 열지 않는다."""
    roots = []
    sid = (tui_session_id() or "").strip()
    if sid:
        session_dir = os.path.join(_tui_sessions_root(), sid)
        roots.append(session_dir)
        roots.append(os.path.join(session_dir, "images"))
    try:
        cwd = ensure_chat_cwd()
    except OSError:
        cwd = os.path.expanduser(CHAT_CWD)
    if cwd:
        roots.append(os.path.join(cwd, "images"))
    roots.append(os.path.join(HOME, "images"))
    out = []
    seen = set()
    for root in roots:
        real = os.path.realpath(os.path.expanduser(root))
        if real in seen:
            continue
        seen.add(real)
        out.append(real)
    return out


def _candidate_image_refs(text):
    refs = []
    for rx in (MARKDOWN_IMAGE_RE, BACKTICK_IMAGE_RE, BARE_IMAGE_RE):
        for match in rx.finditer(text or ""):
            refs.append(match.group("path").strip())
    return refs


def resolve_generated_image_path(raw, roots=None):
    raw = (raw or "").strip().strip("\"'")
    if raw.startswith("file://"):
        raw = raw[7:]
    if not raw:
        return None
    ext = os.path.splitext(raw)[1].lower()
    if ext not in GENERATED_IMAGE_EXTS:
        return None
    roots = roots if roots is not None else generated_image_search_roots()
    candidates = []
    if os.path.isabs(raw):
        candidates.append(raw)
    else:
        rel = raw.lstrip("./")
        for root in roots:
            candidates.append(os.path.join(root, os.path.basename(rel) if os.path.basename(root) == "images" and rel.startswith("images/") else rel))
            candidates.append(os.path.join(root, rel))
            if rel.startswith("images/"):
                candidates.append(os.path.join(root, os.path.basename(rel)))
    allowed = roots
    for cand in candidates:
        try:
            resolved = os.path.realpath(cand)
            stat = os.stat(resolved)
        except OSError:
            continue
        if not os.path.isfile(resolved) or stat.st_size <= 0 or stat.st_size > GENERATED_IMAGE_MAX_BYTES:
            continue
        if not any(_is_under_root(resolved, root) for root in allowed):
            continue
        return resolved
    return None


def extract_generated_image_paths(text):
    """답변 텍스트에서 생성 이미지 실파일을 고른다. 순서 유지, 중복 제거."""
    if not _GRB_SEND_GENERATED_PHOTOS:
        return []
    roots = generated_image_search_roots()
    out = []
    seen = set()
    for raw in _candidate_image_refs(text):
        resolved = resolve_generated_image_path(raw, roots)
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
    return out


def strip_generated_image_refs(text, attachments):
    """보낸 사진의 마크다운/백틱/맨경로를 본문에서 뺀다."""
    if not attachments:
        return (text or "").strip()
    names = {os.path.basename(p) for p in attachments}
    rels = set()
    for path in attachments:
        rels.add(os.path.basename(path))
        rels.add("images/" + os.path.basename(path))
        rels.add(path)

    def drop_match(match):
        raw = (match.group("path") or "").strip()
        base = os.path.basename(raw)
        if raw in rels or base in names:
            return ""
        return match.group(0)

    cleaned = MARKDOWN_IMAGE_RE.sub(drop_match, text or "")
    cleaned = BACKTICK_IMAGE_RE.sub(drop_match, cleaned)
    cleaned = BARE_IMAGE_RE.sub(drop_match, cleaned)
    lines = []
    for line in cleaned.splitlines():
        line = re.sub(r"[ \t]{2,}", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def deliver_photos(paths, caption=""):
    """Upload local photos through Telegram's multipart endpoint."""
    if DRY_RUN:
        return len(paths)
    import mimetypes
    import uuid
    sent = 0
    for path in paths:
        boundary = uuid.uuid4().hex
        try:
            blob = Path(path).read_bytes()
            fields = {"chat_id": str(CHAT_ID), "caption": caption or ""}
            data = b""
            for key, value in fields.items():
                data += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n").encode()
            mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            data += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"photo\"\r\nContent-Type: {mime}\r\n\r\n").encode() + blob
            data += f"\r\n--{boundary}--\r\n".encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendPhoto", data=data, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            with urllib.request.urlopen(req, timeout=60) as response:
                result = json.loads(response.read())
            if result.get("ok") and (result.get("result") or {}).get("message_id"):
                sent += 1
        except (OSError, ValueError):
            print("sendPhoto failed", file=sys.stderr)
    return sent


def mirror_answer(source, text, task_id=None, reply_to=None):
    """본문 1통 + (있으면) 명령 복붙 버블 N통 + (있으면) 추천답변 버블 1통.

    reply_to(T-261013-033) = 사용자 원래 메시지. 클로드처럼 본문을 그 메시지에 답장으로
    단다. 지시 카드가 있으면 종전대로 그 카드가 우선이다.

    발신 순서 = R-C8 4항: 남은 산문 → 복붙 버블 → 추천답변 버블.
    명령 버블만 telegram_code_entity=true (복사 버튼). 추천답변 버블은 같은
    kind=copy_content 여도 이 플래그가 없다 — 확인 버튼 문구이지 명령이 아니다.
    ★kind 가 copy_content 인 이유 = clb 의 버블도 send_copy_content 경로로
    나간다. R-C4 가 그 kind 에 "헤더·구분선·백틱·꼬리말 없이 원문 그대로" 를
    걸어 두므로 장식 없이 착지한다. mesh_group 은 억제라 그룹 로그에 '끝' 이
    두 줄 찍히지 않는다.
    """
    local_print(f"grok answer ({source}):\n{text}")
    photos = extract_generated_image_paths(text)
    if photos:
        deliver_photos(photos)
        text = strip_generated_image_refs(text, photos)
    body, suggested = split_suggested_reply(text)
    body, copy_bubbles = split_copy_content(body)
    if body or (not copy_bubbles and not photos):
        extra = ({"reply_to_message_id": _HANDOFF_CARD.message_id} if _HANDOFF_CARD and _HANDOFF_CARD.message_id
                 else ({"reply_to_message_id": reply_to} if reply_to else {}))
        result = deliver_mesh_event("final", body, task_id=task_id, **extra)
        if _HANDOFF_CARD and _first_sent_message_id(result):
            _HANDOFF_CARD.finish("응답 완료")
    for bubble in copy_bubbles:
        deliver_mesh_event(
            "copy_content",
            bubble,
            task_id=task_id,
            telegram_code_entity=True,
        )
    if CHAT_LANE == "tui":
        sid = (tui_session_id() or "").strip()
        if sid:
            n = len(_tui_final_answer_rows(_read_history_rows(tui_history_path())))
            _tui_cursor_save(sid, n)
    if not suggested:
        # R-C9: 유효한 bubble ID 가 없으면 리액션도 만들지 않는다. 종전엔 버블이
        # 아예 없던 시절이라 본문 첫 chunk 에 👀 를 붙였는데, 그 자리는 규격이
        # 지정한 대상이 아니다(대상 = 추천답변 버블의 첫 message_id).
        return
    cid = register_suggested_reply(suggested)
    bubble = deliver_mesh_event(
        "copy_content",
        suggested,
        task_id=task_id,
        reply_markup=suggested_confirm_markup(cid),
    )
    remember_suggested_message_id(cid, _first_sent_message_id(bubble))
    set_eyes_reaction(CHAT_ID, _first_sent_message_id(bubble))


class _GrokProgressAnchor:
    """One request owns one progress message; ambiguous delivery never reposts it."""

    def __init__(self, task_id=None, reply_to=None):
        self.task_id = task_id
        self.reply_to = reply_to
        self.started = time.time()
        self.message_id = None
        self.attempted = False
        self.closed = False
        self.last_text = None
        self.last_edit = 0
        self.lock = threading.RLock()
        self.handoff = _HANDOFF_CARD if _HANDOFF_CARD and _HANDOFF_CARD.active else None

    def update(self, text):
        with self.lock:
            if self.closed or not text:
                return "anchor"
            if not self.handoff and _HANDOFF_CARD and _HANDOFF_CARD.active:
                self.handoff = _HANDOFF_CARD
            if getattr(self, "wait_for_handoff", False) and not self.handoff:
                return "anchor"
            if self.handoff:
                self.handoff.update(text)
                self.message_id = self.handoff.message_id
                self.last_edit = time.time()
                return "anchor"
            try:
                if not self.attempted:
                    self.attempted = True
                    result = deliver_mesh_event("report", text, task_id=self.task_id, request_progress=True,
                                                reply_to_message_id=self.reply_to)
                    self.message_id = _first_sent_message_id(result)
                    if not self.message_id:
                        print(f"{TUI_LOG_KEY} 진행 수신증 없음 — 중복 방지를 위해 재발송하지 않음", file=sys.stderr)
                    self.last_text = text
                    self.last_edit = time.time()
                elif self.message_id and text != self.last_text:
                    if _tui_progress_anchor_edit(self.message_id, text, task_id=self.task_id,
                                                 reply_markup=stop_button_markup(self)):
                        self.last_text = text
                        self.last_edit = time.time()
            except Exception as exc:  # non-fatal; final answer must still be delivered
                print(f"{TUI_LOG_KEY} 진행 갱신 실패: {exc}", file=sys.stderr)
            return "anchor"

    def close(self, ok, reset=False, text=None, reason=None, interrupted=None):
        with self.lock:
            if self.closed:
                return
            # 마감 편집이 버튼을 다시 싣지 않게 먼저 거둔다 (T-261013-033).
            retire_stop_button(self)
            if self.handoff:
                self.handoff.finish("응답 완료" if ok else ("표시 종료 · 새 요청" if reset else "중단됨"))
                self.closed = True
                return
            if self.message_id:
                self.update(text or _tui_progress_done_line(
                    time.time() - self.started, ok=ok, reset=reset, reason=reason,
                    interrupted=interrupted))
            self.closed = True


_TUI_LOCAL_PROGRESS = {"session": None, "observed": 0, "key": None, "anchor": None, "watch": None}
_TUI_LOCAL_PUBLIC_PROGRESS = {"session": None, "observed": 0, "baseline": 0, "senders": {}}
# T-260914-005: 같은 터미널 질문을 진행 중·최종답에서 두 번 보내지 않는다.
_LOCAL_TUI_PROMPTS_SENT = set()


def _close_local_progress():
    anchor = _TUI_LOCAL_PROGRESS["anchor"]
    if anchor:
        anchor.close(False, reset=True)
        _TUI_LOCAL_PROGRESS["anchor"] = None
    _TUI_LOCAL_PROGRESS["watch"] = None


_HANDOFF_CARD = None


def handoff_card():
    global _HANDOFF_CARD
    if _HANDOFF_CARD is None:
        def send(body):
            return _first_sent_message_id(deliver_mesh_event("report", body, handoff=True, request_progress=True))
        def edit(mid, body):
            result = deliver_mesh_event("report", body, handoff=True, telegram_method="editMessageText",
                                        message_id=mid, request_progress=True)
            return any(d.get("result") in {"sent", "skipped_unchanged"} for d in result.get("deliveries", []))
        _HANDOFF_CARD = _turn_mirror.HandoffCard(
            os.path.join(STATE_DIR, f"grok-bridge-{NAME}.handoff.json"), send, edit)
    return _HANDOFF_CARD


def begin_handoff(text, key):
    context = _turn_mirror.handoff_context(text, NAME, "grok")
    if not context:
        if _HANDOFF_CARD is not None:
            _HANDOFF_CARD.forget()
        return False
    handoff_card().begin(context, key)
    return True


def _deliver_local_tui_prompt(question, key):
    """터미널에 막 친 질문을 최종답 전에 폰으로 올린다 (T-260914-005)."""
    global _LOCAL_TUI_PROMPTS_SENT
    if not question or key in _LOCAL_TUI_PROMPTS_SENT:
        return False
    if begin_handoff(question, key):
        _LOCAL_TUI_PROMPTS_SENT.add(key)
        return True
    prompt = _turn_mirror.format_prompt_mirror(question)
    if not prompt:
        return False
    kind = "report" if is_dispatch_prompt(question) else "final"
    # Approved directives belong to the user request, not background status spam.
    result = deliver_mesh_event(kind, prompt, request_progress=(kind == "report"))
    if not _first_sent_message_id(result):
        return False
    _LOCAL_TUI_PROMPTS_SENT.add(key)
    print(f"{TUI_LOG_KEY} local prompt 즉시 배달", file=sys.stderr)
    return True


def _mark_phone_progress_observed(request_text=""):
    """Do not reopen a phone request as a local turn after its worker exits."""
    sid = (tui_session_id() or "").strip()
    if not sid:
        return
    rows = _read_history_rows(tui_history_path())
    observed = len(rows)
    if request_text:
        matches = [idx for idx, row in enumerate(rows)
                   if _tui_user_query_text(row) == request_text.strip()]
        if not matches:
            return
        observed = matches[-1] + 1
    public_state = _TUI_LOCAL_PUBLIC_PROGRESS
    if public_state["session"] != sid:
        public_state.update(session=sid, observed=len(rows), baseline=observed, senders={})
    else:
        public_state["baseline"] = max(public_state["baseline"], observed)
    public_state["observed"] = len(rows)
    _save_local_public_progress(public_state)
    state = _TUI_LOCAL_PROGRESS
    if state["session"] != sid:
        _close_local_progress()
        state.update(session=sid, observed=observed, key=None, anchor=None, watch=None)
    else:
        state["observed"] = max(state["observed"], observed)


def _observe_local_progress(sid, rows):
    """Observe new local requests only; old history at attach is never replayed."""
    state = _TUI_LOCAL_PROGRESS
    if state["session"] != sid or len(rows) < state["observed"]:
        if state["anchor"]:
            state["anchor"].close(False, reset=True)
        state.update(session=sid, observed=len(rows), key=None, anchor=None, watch=None)
        return
    questions = [(idx, _tui_user_query_text(row)) for idx, row in enumerate(rows)]
    questions = [(idx, text) for idx, text in questions if text]
    if not questions:
        state["observed"] = len(rows)
        return
    idx, question = questions[-1]
    key = (sid, idx, question)
    fresh = _tui_request_rows_after(rows, idx)
    complete = bool(_tui_final_answer_rows(fresh))
    failed = any(row.get("type") == "error" for row in fresh if isinstance(row, dict))
    if key != state["key"]:
        if state["anchor"]:
            state["anchor"].close(False, reset=True)
        state.update(key=key, anchor=None, watch=None)
        if idx >= state["observed"] and not complete and not failed:
            _deliver_local_tui_prompt(question, key)
            state["anchor"] = _GrokProgressAnchor()
    state["observed"] = len(rows)
    anchor = state["anchor"]
    if not anchor or anchor.closed:
        return
    if complete or failed:
        anchor.close(complete and not failed, text="작업 중단 · 오류 발생" if failed else None)
        state["watch"] = None
        return
    details = _tui_tool_call_details(fresh)
    stage = _tui_progress_line(details)
    now = time.time()
    if stage != getattr(anchor, "stage", None) or now - anchor.last_edit >= TUI_PROGRESS_EDIT_INTERVAL:
        anchor.update(_tui_progress_line(details, now - anchor.started))
        anchor.stage = stage
    _offer_local_stop_button(state, sid, anchor)


def _offer_local_stop_button(state, sid, anchor):
    """터미널에서 시작한 턴의 진행 카드에도 「중지」를 붙인다 (T-261107-014).

    폰 턴은 붙여넣기 직후 첫 turn_started 를 묶지만(offer_stop_button 의 폰 잡 경로),
    터미널 턴은 이미 열린 채 발견되므로 events.jsonl 꼬리의 열린 turn_started 를 묶는다.
    묶이면 폰 턴과 같은 버튼·같은 누름 경로(press_stop)·같은 회수(anchor.close)다.
    열린 턴을 못 묶으면 버튼 없이 종전 진행 카드만 간다. 사람이 터미널에서 Ctrl+C 로
    끊어 최종답 없이 끝난 턴은 카드를 「중단」으로 닫는다 — 안 그러면 다음 요청까지
    「아직 하고 있어」가 남는다(원칙 6).
    카드 하나는 턴 하나만 묶는다. 묶은 턴이 끝나면 state["watch"] 를 False 로 남겨,
    최종답 줄을 기다리며 열려 있는 카드가 뒤에 열린 다른 턴(폰 턴 포함)의 버튼을 가져가지
    않게 한다. 새 질문·세션이 바뀌면 None 으로 돌아가 다시 묶는다.
    """
    if not STOP_BUTTON or anchor is None or anchor.closed or not anchor.message_id:
        return False
    watch = state.get("watch")
    if watch is False:
        return False
    if watch is None:
        try:
            history = tui_history_path()
            if _is_session_store(history):
                # 새 그록은 열린 턴을 적어 두지 않는다. 화면에 도는 표시가 보이면 그 턴이다 (T-261225-088).
                watch = _GrokScreenTurnWatch(sid, open_turn=True).poll()
                watch = watch if watch.turn else None
            else:
                watch = _GrokTurnWatch.open_turn(_tui_events_path(history), sid)
        except Exception as exc:  # noqa: BLE001 — 감시가 깨져도 진행 카드·최종답은 종전대로 간다
            print(f"{TUI_LOG_KEY} 터미널 턴 묶기 실패 — 버튼 없이 계속: {exc}", file=sys.stderr)
            return False
        if watch is None:
            return False
        state["watch"] = watch
    try:
        watch.poll()
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} 터미널 턴 감시 실패 — 버튼 없이 계속: {exc}", file=sys.stderr)
        state["watch"] = None
        return False
    ended = watch.ended
    if ended:
        if ended["outcome"] == SCREEN_REST and time.time() - ended["at"] < TUI_TURN_END_GRACE:
            return False  # 기록이 화면보다 늦을 수 있다. 답이 오면 위에서 카드를 닫는다
        retire_stop_button(anchor)
        state["watch"] = False
        if ended["outcome"] == "cancelled" and ended["trigger"] in USER_CANCEL_TRIGGERS:
            anchor.close(False, interrupted=ended["trigger"])
        elif ended["outcome"] == SCREEN_REST:
            anchor.close(False, interrupted=SCREEN_REST)  # 답 없이 쉬는 화면으로 돌아왔다
        return False
    return offer_stop_button(anchor, watch)


def _save_local_public_progress(state):
    with _PUBLIC_PROGRESS_LOCK:
        saved = _tui_json_load(PUBLIC_PROGRESS_FILE)
        observations = saved.get("local_observations", {})
        if not isinstance(observations, dict):
            observations = {}
        observations[state["session"]] = {key: state[key] for key in ("baseline", "observed")}
        saved["local_observations"] = dict(list(observations.items())[-16:])
        _tui_json_save(PUBLIC_PROGRESS_FILE, saved)


def _prepare_local_public_progress(sid, rows):
    state = _TUI_LOCAL_PUBLIC_PROGRESS
    previous = (state["session"], state["baseline"], state["observed"])
    if state["session"] != sid or len(rows) < state["observed"]:
        with _PUBLIC_PROGRESS_LOCK:
            saved = _tui_json_load(PUBLIC_PROGRESS_FILE).get("local_observations", {})
        observation = saved.get(sid, {}) if isinstance(saved, dict) else {}
        baseline = observation.get("baseline") if isinstance(observation, dict) else None
        observed = observation.get("observed") if isinstance(observation, dict) else None
        valid = (type(baseline) is int and type(observed) is int
                 and 0 <= baseline <= observed <= len(rows))
        state.update(session=sid, baseline=baseline if valid else len(rows), senders={})
    state["observed"] = len(rows)
    if previous != (state["session"], state["baseline"], state["observed"]):
        _save_local_public_progress(state)
    return state


def _flush_local_public_progress(sid, rows, position, question):
    state = _TUI_LOCAL_PUBLIC_PROGRESS
    if not question or position < state["baseline"]:
        return True
    key = (position, question)
    sender = state["senders"].get(key)
    if sender is None:
        sender = _GrokPublicProgress(f"{tui_history_path()}:{position}:{question.strip()}", session_id=sid)
        state["senders"][key] = sender
        if len(state["senders"]) > 128:
            state["senders"].pop(next(iter(state["senders"])))
    fresh = _tui_request_rows_after(rows, position)
    if any(_tui_public_progress_text(row, sid) for row in fresh):
        prompt_key = (sid, position, question)
        prompt_hash = hashlib.sha256(json.dumps(prompt_key).encode("utf-8")).hexdigest()
        with _PUBLIC_PROGRESS_LOCK:
            saved = _tui_json_load(PUBLIC_PROGRESS_FILE)
            prompt_sent = saved.get("prompt_sent", [])
            if not isinstance(prompt_sent, list):
                prompt_sent = []
            if prompt_hash in prompt_sent:
                _LOCAL_TUI_PROMPTS_SENT.add(prompt_key)
            elif prompt_key in _LOCAL_TUI_PROMPTS_SENT or _deliver_local_tui_prompt(question, prompt_key):
                saved["prompt_sent"] = (prompt_sent + [prompt_hash])[-512:]
                _tui_json_save(PUBLIC_PROGRESS_FILE, saved)
            else:
                return False
    return sender.flush(fresh)



def mirror_local_tui_turns():
    """커서 이후의 최종답을, 그 답을 부른 질문과 함께 폰으로 올린다 (T-260824-036).

    ★커서가 이 세션 것이 아니면 현재 개수로 baseline 만 잡고 0 을 돌려준다 — 켠 순간
      과거 일기장이 통째로 폰에 쏟아지는 걸 막는다(harvest_orphaned_tui_finals 와 같은 계약).
    """
    if CHAT_LANE != "tui" or not TUI_MIRROR_LOCAL:
        return 0
    sid = (tui_session_id() or "").strip()
    if not sid:
        _close_local_progress()
        return 0
    rows = _read_history_rows(tui_history_path())
    _tui_rebase_if_history_switched(sid, rows)
    _prepare_local_public_progress(sid, rows)
    finals = _tui_final_answer_indices(rows)
    cur = _tui_cursor_load()
    if cur.get("session_id") != sid:
        _tui_cursor_save(sid, len(finals))
        _observe_local_progress(sid, rows)
        return 0
    try:
        already = int(cur.get("finals_sent") or 0)
    except (TypeError, ValueError):
        already = 0
    sent = 0
    already = _tui_cursor_clamp(already, len(finals))
    for final_number, pos in enumerate(finals[already:], start=already):
        answer = str(rows[pos].get("content") or "").strip()
        if not answer:
            continue
        back, question, background = _tui_answer_origin(rows, pos)
        if not _flush_local_public_progress(sid, rows[:pos + 1], back, question):
            _tui_cursor_save(sid, final_number)
            return sent
        if question:
            _deliver_local_tui_prompt(question, (sid, back, question))
        if background:
            answer = _tui_background_answer_text(answer)
        print(f"{TUI_LOG_KEY} local mirror 배달", file=sys.stderr)
        mirror_answer(TUI_MIRROR_LOCAL_SOURCE, answer)
        sent += 1
    # 보낼 게 0 건이었던 tick 도 커서를 전진시킨다 — 안 그러면 매번 같은 자리를 다시 읽는다.
    _tui_cursor_save(sid, len(finals))
    questions = [(idx, _tui_user_query_text(row)) for idx, row in enumerate(rows)]
    questions = [(idx, question) for idx, question in questions if question]
    if questions:
        idx, question = questions[-1]
        if not _flush_local_public_progress(sid, rows, idx, question):
            return sent
    _observe_local_progress(sid, rows)
    return sent


def _mirror_finals_before_request(request_text):
    """이 글보다 먼저 끝난, 창에서 시작한 턴의 답을 먼저 올린다 (T-261225-088). 올린 수를 준다.

    답을 배달하면 커서가 그때까지의 최종답을 모두 보낸 것으로 센다. 텔레그램 글이 기다리는 동안 끝난
    창 턴의 답은 그때 건너뛰어져 폰에 한 번도 안 왔다. 미러는 잡이 도는 동안 비켜서 있어서 못 올린다.
    session.sqlite 를 읽는 새 그록에서만 한다. 옛 그록의 길은 그대로다.
    """
    path = tui_history_path()
    sid = (tui_session_id() or "").strip()
    wanted = (request_text or "").strip()
    if CHAT_LANE != "tui" or not TUI_MIRROR_LOCAL or not sid or not wanted or not _is_session_store(path):
        return 0
    cur = _tui_cursor_load()
    if cur.get("session_id") != sid:
        return 0
    rows = _read_history_rows(path)
    asked = [idx for idx, row in enumerate(rows) if _tui_user_query_text(row) == wanted]
    if not asked:
        return 0
    finals = _tui_final_answer_indices(rows)
    try:
        already = _tui_cursor_clamp(int(cur.get("finals_sent") or 0), len(finals))
    except (TypeError, ValueError):
        return 0
    sent = 0
    for pos in finals[already:]:
        if pos >= asked[-1]:
            break
        answer = str(rows[pos].get("content") or "").strip()
        if not answer:
            continue
        back, question, background = _tui_answer_origin(rows, pos)
        if question:
            _deliver_local_tui_prompt(question, (sid, back, question))
        if background:
            answer = _tui_background_answer_text(answer)
        print(f"{TUI_LOG_KEY} 기다리던 글보다 먼저 끝난 창 턴의 답 배달", file=sys.stderr)
        mirror_answer(TUI_MIRROR_LOCAL_SOURCE, answer)
        sent += 1
    return sent


def tui_local_mirror_ticker():
    """일기장을 주기적으로 훔쳐본다. 폰발 턴이 도는 동안엔 비켜선다.

    ★한 번의 예외로 스레드가 죽으면 그 뒤로는 조용히 아무것도 안 미러한다 — 침묵
      실패가 제일 나쁘다(원칙 6). 예외는 찍고 다음 tick 으로 넘어간다.
    """
    while True:
        time.sleep(TUI_MIRROR_LOCAL_INTERVAL)
        try:
            if _TUI_JOB_ACTIVE.is_set() or not GROK_LOCK.acquire(blocking=False):
                continue
            try:
                tui_follow_session_rotation()
                sent = mirror_local_tui_turns()
            finally:
                GROK_LOCK.release()
            if sent:
                print(f"{TUI_LOG_KEY} local mirror {sent}건", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"{TUI_LOG_KEY} local mirror 실패: {exc}", file=sys.stderr)


def mirror_error(source, text, task_id=None):
    msg = tr('grok 호출 실패: {v0}', v0=text)
    if CHAT_LANE != 'tui':
        msg += '\n' + _flow_progress.recovery_notice('failed', tr=tr)
    local_print(f"{msg} ({source})")
    deliver_mesh_event("error", msg, task_id=task_id)


def process_job(source, text, task_id=None, reply_to=None):
    if consume_language_command(text):
        return
    if slash_token(text) == "/model":
        if is_awaiting_human() and source != "telegram":
            return
        handle_model_command(text)
        return

    if CHAT_LANE == "tui" and slash_token(text) in TUI_RESET_TOKENS:
        handle_tui_reset(source, task_id=task_id)
        return
    if is_awaiting_human() and source != "telegram":
        print(f"{TUI_LOG_KEY} /clear 이후 기계 잡 폐기 source={source}", file=sys.stderr)
        return
    incoming_handoff = _turn_mirror.handoff_context(text, NAME, "grok")
    if CHAT_LANE == "tui" and incoming_handoff:
        _close_local_progress()
        if _HANDOFF_CARD:
            _HANDOFF_CARD.forget()
    if CHAT_LANE != "tui" or not incoming_handoff:
        _close_local_progress()
        begin_handoff(text, f"job:{time.time_ns()}")
    mirror_prompt(source, text)
    started = time.time()
    typing_stop = start_typing()
    progress = _GrokProgressAnchor(task_id, reply_to=reply_to)
    progress.wait_for_handoff = bool(CHAT_LANE == "tui" and incoming_handoff)
    on_progress = progress.update
    close_anchor = progress.close
    if CHAT_LANE != "tui" or not incoming_handoff:
        on_progress(_tui_progress_line([], 0))

    outcome = {"ok": False, "reset": False, "reason": None, "interrupted": None}
    try:
        while True:
            try:
                with GROK_LOCK:
                    _close_local_progress()
                    global _JOB_SOURCE
                    _JOB_SOURCE = source or "telegram"
                    answer, _cost_usd = _execute_with_session(
                        CHAT_ID, text, on_progress=on_progress
                    )
                break
            except GrokCardBlocked:  # hold the text
                typing_stop.set()
                on_progress(_ask_tr("waiting"))
                _hold_until_card_closes()
                typing_stop, progress.started = start_typing(), time.time()
                on_progress(_tui_progress_line([], 0))
        outcome["ok"] = True
    except GrokTurnCancelled as exc:
        # 사람·즉시입력이 멈춘 턴이다. 실패 통을 보내지 않고 카드만 「중단」으로 닫는다.
        print(f"{TUI_LOG_KEY} 네이티브 턴 취소 trigger={exc.trigger or '?'}", file=sys.stderr)
        outcome["interrupted"] = exc.trigger or "cancelled"
        _tui_inflight_clear()
        return
    except GrokExecError as exc:
        if "레인을 되세웠" in str(exc):
            print(f"{TUI_LOG_KEY} /clear 가 물린 잡을 접었다", file=sys.stderr)
            outcome["reset"] = True
            return
        outcome["reason"] = str(exc)
        mirror_error(source, str(exc), task_id=task_id)
        return
    except Exception as exc:  # noqa: BLE001
        print(f"grok bridge 처리 실패: {exc}", file=sys.stderr)
        outcome["reason"] = "내부 오류"
        mirror_error(source, "내부 오류", task_id=task_id)
        return
    finally:
        typing_stop.set()
        # ★return 이 먼저 도는 갈래(에러 2종·취소)에서도 앵커는 닫힌다 — finally 라서.
        close_anchor(outcome["ok"], reset=outcome["reset"], reason=outcome.get("reason"),
                     interrupted=outcome.get("interrupted"))
    try:
        _mirror_finals_before_request(text)
    except Exception as exc:  # noqa: BLE001 — 이 답은 그래도 보낸다
        print(f"{TUI_LOG_KEY} 먼저 끝난 창 턴의 답 배달 실패: {exc}", file=sys.stderr)
    thread = {"reply_to": reply_to} if reply_to else {}
    mirror_answer(source, answer, task_id=task_id, **thread)
    _tui_inflight_clear()


def job_worker():
    try:
        if CHAT_LANE == "tui":
            _tui_wait_inflight_if_any()
            harvested = harvest_orphaned_tui_finals()
            if harvested:
                print(f"{TUI_LOG_KEY} startup harvest {harvested}건", file=sys.stderr)
            _tui_inflight_clear()
    except Exception as exc:  # noqa: BLE001
        print(f"{TUI_LOG_KEY} startup harvest 실패: {exc}", file=sys.stderr)
    while True:
        job = JOBS.get()
        health_mark(last_job_started_at=time.time())
        try:
            # 3튜플 = busy 삽입분의 ★회수 잡 (T-260830-040). 일반 잡은 종전 2튜플 그대로다 —
            # 회수 잡을 일반 잡으로 흘리면 같은 질문을 다시 붙여넣어 턴이 두 번 돈다.
            source, text = job[0], job[1]
            meta = job[2] if len(job) > 2 else None
            # 앞 잡의 턴은 끝났다 — 그 턴의 즉시입력 안내를 닫는다 (T-261013-033).
            #   안내를 못 닫아도 이 잡은 돈다. 여기서 예외가 나면 사용자 메시지를 버린다.
            try:
                retire_send_now_card()
            except Exception as exc:  # noqa: BLE001
                print(f"{TUI_LOG_KEY} 즉시입력 안내 정리 실패: {exc}", file=sys.stderr)
            # 미러는 이 플래그가 내려갈 때까지 비켜선다 (T-260824-036). process_job 은
            # GROK_LOCK 을 놓은 뒤에 답을 배달·커서 갱신하므로 락만으로는 창이 남는다.
            _TUI_JOB_ACTIVE.set()
            if isinstance(meta, dict) and meta.get("kind") == "injected_harvest":
                process_injected_harvest(source, text, meta)
            else:
                process_job(source, text, reply_to=meta.get("reply_to") if isinstance(meta, dict) else None)
        except Exception as exc:  # noqa: BLE001
            print(f"grok bridge worker 실패: {exc}", file=sys.stderr)
        finally:
            try:
                if CHAT_LANE == "tui":
                    _mark_phone_progress_observed(text)
            except Exception as exc:  # noqa: BLE001
                print(f"{TUI_LOG_KEY} phone progress observation failed: {exc}", file=sys.stderr)
            _TUI_JOB_ACTIVE.clear()
            JOBS.task_done()
            health_mark(last_job_done_at=time.time(), done=1)



VOICE_PROMPT_PREFIX = "[VOICE] "


def handle_message_text(text, source="telegram", reply_to=None):
    """reply_to = 사용자 원래 메시지 번호. 진행 카드·최종 답을 그 메시지에 답장으로 단다."""
    text = (text or "").strip()
    if not text:
        return

    if consume_language_command(text):
        return

    if text.lower() in ("/start", "/ping"):
        msg = tr('grok 헤드리스 모드 작동중')
        local_print(msg)
        deliver_mesh_event("report", msg)
        return

    if slash_token(text) == "/model":
        if is_awaiting_human() and source != "telegram":
            return
        handle_model_command(text)
        return

    if CHAT_LANE == "tui" and slash_token(text) in TUI_RESET_TOKENS:
        handle_tui_reset(source)
        return

    if is_awaiting_human():
        if source == "telegram" and not slash_token(text):
            clear_awaiting_human()
        else:
            print(f"{TUI_LOG_KEY} /clear 이후 기계 주입 폐기 source={source}", file=sys.stderr)
            return

    # 자비스(시리) 음성 입력 가시화 (T-260827-024): fifo 로 들어온 [VOICE] 입력은
    # 텔레그램 발화가 아니라 질문이 폰에 안 남는다 — enqueue 즉시 원문을 챗에 미러.
    # telegram 발 [VOICE] 는 이미 사용자 말풍선이 있으므로 미러하지 않는다.
    if source == "local" and text.startswith(VOICE_PROMPT_PREFIX):
        deliver_mesh_event("final", tr('음성 입력: {v0}', v0=text[len(VOICE_PROMPT_PREFIX):]))

    # 사람 텔레그램 + 도는 턴 → 바로 붙여 끊는다 (T-260829-026).
    # 못 넣으면(기계 주입·끄기·한가함) 줄 세움 + 상태줄 표시(T-260823-021).
    # ★넣었어도 큐에는 ★회수 잡을 태운다 (T-260830-040) — 안 그러면 그 질문의 답을
    #   기다리는 주체도 배달하는 주체도 없어 창에만 남는다. 붙여넣기는 이미 끝났으므로
    #   회수 잡은 다시 붙여넣지 않는다(meta.kind=injected_harvest).
    injected = maybe_busy_inject_telegram(text, source)
    if injected:
        JOBS.put((source, text, injected))
        health_mark(last_enqueue_at=time.time(), enqueued=1)
        return

    busy = GROK_LOCK.locked()
    # 3튜플이어도 kind 가 없으면 일반 잡이다 — 회수 잡 판정은 meta.kind 로만 한다.
    JOBS.put((source, text, {"reply_to": reply_to}) if reply_to else (source, text))
    health_mark(last_enqueue_at=time.time(), enqueued=1)
    if busy:
        announce_queued_in_tui(text)


def safe_filename_part(value):
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "-" for ch in str(value or ""))
    return cleaned.strip("-")[:80] or "file"


def suffix_from_metadata(file_name="", mime_type="", default=".bin"):
    suffix = os.path.splitext(file_name or "")[1].lower()
    if suffix:
        return suffix
    guessed = mimetypes.guess_extension(mime_type or "")
    return guessed.lower() if guessed else default


def format_metadata(metadata):
    parts = []
    for key, value in (metadata or {}).items():
        if value in (None, "", [], {}):
            continue
        parts.append(f"{key}={value}")
    return "; ".join(parts)


def media_output_dir():
    return os.path.join(STATE_DIR, "grok-telegram-bridge-media", NAME)


def download_file(file_id, output_dir, name_hint, default_suffix=".bin", allowed_extensions=None):
    """Telegram getFile → 로컬 저장. clb download_file 과 같은 청크·재시도 계약."""
    payload = tg("getFile", file_id=file_id)
    if not payload or not payload.get("ok") or not isinstance(payload.get("result"), dict):
        raise RuntimeError("Telegram getFile failed")
    file_path = str(payload["result"].get("file_path") or "")
    if not file_path:
        raise RuntimeError("Telegram getFile returned empty file_path")

    suffix = os.path.splitext(file_path)[1].lower() or default_suffix
    if allowed_extensions is not None and suffix not in allowed_extensions:
        suffix = default_suffix
    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, f"{safe_filename_part(name_hint)}{suffix}")

    quoted_path = urllib.parse.quote(file_path, safe="/")
    request = urllib.request.Request(f"https://api.telegram.org/file/bot{TOKEN}/{quoted_path}")
    last_err = None
    for attempt in range(3):
        try:
            buf = bytearray()
            with urllib.request.urlopen(request, timeout=DOWNLOAD_ATTEMPT_TIMEOUT) as response:
                while True:
                    chunk = response.read(1 << 16)
                    if not chunk:
                        break
                    buf.extend(chunk)
            with open(output_path, "wb") as fh:
                fh.write(bytes(buf))
            return output_path
        except (OSError, http.client.HTTPException) as err:
            last_err = err
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"file download failed after 3 attempts: {last_err}")


def transcribe_audio(media_path):
    template = AUDIO_TRANSCRIBE_CMD
    if not template:
        return "", "not_available: set GRB_AUDIO_TRANSCRIBE_CMD to enable audio transcription"
    quoted_path = shlex.quote(str(media_path))
    cmd = template.replace("{path}", quoted_path) if "{path}" in template else f"{template} {quoted_path}"
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=AUDIO_TRANSCRIBE_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return "", f"failed: transcription timed out after {AUDIO_TRANSCRIBE_TIMEOUT}s"
    except OSError as exc:
        return "", f"failed: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        suffix = f": {detail[-1][:200]}" if detail else ""
        return "", f"failed: transcription command rc={proc.returncode}{suffix}"
    transcript = (proc.stdout or "").strip()
    if not transcript:
        return "", "failed: transcription command returned empty stdout"
    return transcript[:12000], "ok"


def image_prompt_text(caption_text, image_path, metadata):
    lines = [
        "[Telegram image received]",
        f"local_path: {image_path}",
    ]
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.extend(
        [
            "",
            "Open the local image path, inspect it, and answer the Telegram user in Korean. "
            "Keep the answer concise and useful.",
        ]
    )
    return "\n".join(lines)


def audio_prompt_text(media_kind, caption_text, media_path, metadata, transcript, transcript_status):
    lines = [
        "[Telegram audio received]",
        f"local_path: {media_path}",
        f"media_kind: {media_kind}",
    ]
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.append("")
    if transcript:
        lines.extend(["transcript:", transcript])
    else:
        lines.append(f"transcript_status: {transcript_status}")
    lines.extend(
        [
            "",
            "Answer the Telegram user in Korean. If transcript is unavailable, say the audio file "
            "was received and ask for text or GRB_AUDIO_TRANSCRIBE_CMD setup when needed.",
        ]
    )
    return "\n".join(lines)


def video_prompt_text(
    media_kind,
    caption_text,
    media_path,
    metadata,
    thumbnail_path,
    transcript,
    transcript_status,
):
    lines = [
        "[Telegram video received]",
        f"local_path: {media_path}",
        f"media_kind: {media_kind}",
    ]
    if thumbnail_path:
        lines.append(f"thumbnail_path: {thumbnail_path}")
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.append("")
    if transcript:
        lines.extend(["audio_transcript:", transcript])
    else:
        lines.append(f"audio_transcript_status: {transcript_status}")
    lines.extend(
        [
            "",
            "Open thumbnail_path with the local image tool if present. Answer the Telegram user "
            "in Korean based on the local video path, thumbnail, caption, metadata, and transcript. "
            "If the video cannot be inspected directly, state that limitation briefly.",
        ]
    )
    return "\n".join(lines)


def document_prompt_text(caption_text, media_path, metadata):
    lines = [
        "[Telegram file received]",
        f"local_path: {media_path}",
        "media_kind: document",
    ]
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.extend(
        [
            "",
            "Answer the Telegram user in Korean. Use the local_path and metadata above. "
            "If the file cannot be inspected directly, say that the file was received and "
            "ask for the specific action needed.",
        ]
    )
    return "\n".join(lines)


def download_thumbnail(media, media_dir, update_id):
    thumbnail = media.get("thumbnail") or media.get("thumb")
    if not isinstance(thumbnail, dict) or not thumbnail.get("file_id"):
        return None
    name_hint = f"telegram-video-thumb-{update_id}-{thumbnail.get('file_unique_id') or thumbnail.get('file_id')}"
    try:
        return download_file(
            str(thumbnail["file_id"]),
            media_dir,
            name_hint,
            default_suffix=".jpg",
            allowed_extensions=IMAGE_EXTENSIONS,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"thumbnail download failed: {exc}", file=sys.stderr)
        return None


def _pick_largest_photo(photos):
    candidates = [item for item in photos if isinstance(item, dict) and item.get("file_id")]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            int(item.get("file_size") or 0),
            int(item.get("width") or 0) * int(item.get("height") or 0),
        ),
    )


def prompt_from_telegram_message(message, update_id):
    """글이면 본문, 미디어면 로컬 경로 프롬프트. clb prompt_from_telegram_message 동형(위치공유 제외)."""
    raw_text = message.get("text")
    if isinstance(raw_text, str) and raw_text.strip():
        return raw_text

    caption = message.get("caption")
    caption_text = caption.strip() if isinstance(caption, str) else ""
    dest = media_output_dir()

    try:
        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            photo = _pick_largest_photo(photos)
            if photo:
                name_hint = f"telegram-{update_id}-{photo.get('file_unique_id') or photo.get('file_id')}"
                image_path = download_file(
                    str(photo["file_id"]),
                    dest,
                    name_hint,
                    default_suffix=".jpg",
                    allowed_extensions=IMAGE_EXTENSIONS,
                )
                return image_prompt_text(
                    caption_text,
                    image_path,
                    {
                        "width": photo.get("width"),
                        "height": photo.get("height"),
                        "file_size": photo.get("file_size"),
                    },
                )

        document = message.get("document") if isinstance(message.get("document"), dict) else None

        if document and str(document.get("mime_type") or "").startswith("image/"):
            file_id = str(document.get("file_id") or "")
            if file_id:
                name_hint = f"telegram-{update_id}-{document.get('file_unique_id') or file_id}"
                default_suffix = suffix_from_metadata(
                    str(document.get("file_name") or ""),
                    str(document.get("mime_type") or ""),
                    ".jpg",
                )
                image_path = download_file(
                    file_id,
                    dest,
                    name_hint,
                    default_suffix=default_suffix,
                    allowed_extensions=IMAGE_EXTENSIONS,
                )
                return image_prompt_text(
                    caption_text,
                    image_path,
                    {
                        "mime_type": document.get("mime_type"),
                        "file_name": document.get("file_name"),
                        "file_size": document.get("file_size"),
                    },
                )

        audio = None
        audio_kind = ""
        for key, kind in (("voice", "voice"), ("audio", "audio")):
            candidate = message.get(key)
            if isinstance(candidate, dict) and candidate.get("file_id"):
                audio = candidate
                audio_kind = kind
                break
        if audio is None and document and document.get("file_id"):
            mime_type = str(document.get("mime_type") or "")
            file_name = str(document.get("file_name") or "")
            if mime_type.startswith("audio/") or os.path.splitext(file_name)[1].lower() in AUDIO_EXTENSIONS:
                audio = document
                audio_kind = "audio_document"
        if audio is not None:
            file_id = str(audio.get("file_id") or "")
            name_hint = f"telegram-{update_id}-{audio.get('file_unique_id') or file_id}"
            default_suffix = suffix_from_metadata(
                str(audio.get("file_name") or ""),
                str(audio.get("mime_type") or ""),
                ".ogg" if audio_kind == "voice" else ".mp3",
            )
            media_path = download_file(
                file_id,
                dest,
                name_hint,
                default_suffix=default_suffix,
                allowed_extensions=AUDIO_EXTENSIONS,
            )
            transcript, transcript_status = transcribe_audio(media_path)
            return audio_prompt_text(
                audio_kind,
                caption_text,
                media_path,
                {
                    "duration": audio.get("duration"),
                    "mime_type": audio.get("mime_type"),
                    "file_name": audio.get("file_name"),
                    "title": audio.get("title"),
                    "performer": audio.get("performer"),
                    "file_size": audio.get("file_size"),
                },
                transcript,
                transcript_status,
            )

        video = None
        video_kind = ""
        for key, kind in (("video", "video"), ("video_note", "video_note"), ("animation", "animation")):
            candidate = message.get(key)
            if isinstance(candidate, dict) and candidate.get("file_id"):
                video = candidate
                video_kind = kind
                break
        if video is None and document and document.get("file_id"):
            mime_type = str(document.get("mime_type") or "")
            file_name = str(document.get("file_name") or "")
            if mime_type.startswith("video/") or os.path.splitext(file_name)[1].lower() in VIDEO_EXTENSIONS:
                video = document
                video_kind = "video_document"
        if video is not None:
            file_id = str(video.get("file_id") or "")
            name_hint = f"telegram-{update_id}-{video.get('file_unique_id') or file_id}"
            default_suffix = suffix_from_metadata(
                str(video.get("file_name") or ""),
                str(video.get("mime_type") or ""),
                ".mp4",
            )
            media_path = download_file(
                file_id,
                dest,
                name_hint,
                default_suffix=default_suffix,
                allowed_extensions=VIDEO_EXTENSIONS,
            )
            thumbnail_path = download_thumbnail(video, dest, update_id)
            transcript, transcript_status = transcribe_audio(media_path)
            return video_prompt_text(
                video_kind,
                caption_text,
                media_path,
                {
                    "duration": video.get("duration"),
                    "mime_type": video.get("mime_type"),
                    "file_name": video.get("file_name"),
                    "width": video.get("width") or video.get("length"),
                    "height": video.get("height") or video.get("length"),
                    "file_size": video.get("file_size"),
                },
                thumbnail_path,
                transcript,
                transcript_status,
            )

        if document and document.get("file_id"):
            file_id = str(document.get("file_id") or "")
            name_hint = f"telegram-{update_id}-{document.get('file_unique_id') or file_id}"
            default_suffix = suffix_from_metadata(
                str(document.get("file_name") or ""),
                str(document.get("mime_type") or ""),
                ".bin",
            )
            media_path = download_file(
                file_id,
                dest,
                name_hint,
                default_suffix=default_suffix,
            )
            return document_prompt_text(
                caption_text,
                media_path,
                {
                    "mime_type": document.get("mime_type"),
                    "file_name": document.get("file_name"),
                    "file_size": document.get("file_size"),
                },
            )
    except Exception as exc:  # noqa: BLE001
        print(f"telegram media download 실패: {exc}", file=sys.stderr)
        if caption_text:
            return caption_text
        raise

    return caption_text


def _update_message_id(upd):
    """답장으로 이을 원래 메시지 번호 (T-261013-033). 없으면 None."""
    msg = upd.get("message") or upd.get("edited_message") or {}
    mid = msg.get("message_id") if isinstance(msg, dict) else None
    return mid if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0 else None


def telegram_prompt_from_update(upd):
    """폴러가 쓰는 진입점. 글·미디어를 한 경로로 돌려준다. 해당 챗이 아니면 빈 문자열."""
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return ""
    if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
        return ""
    try:
        return (prompt_from_telegram_message(msg, upd.get("update_id")) or "").strip()
    except Exception as exc:  # noqa: BLE001
        print(f"telegram media 처리 실패: {exc}", file=sys.stderr)
        return ""


# cub health.json 과 같은 뜻의 연속 실패 수. 백오프·종료에는 쓰지 않는다.
_POLL_FAIL_STREAK = 0


def telegram_poller():
    global _POLL_FAIL_STREAK
    offset = _read(OFFSET_FILE)
    offset = int(offset) if offset.isdigit() else 0
    while True:
        res = tg(
            "getUpdates",
            offset=offset,
            timeout=GETUPDATES_LONG_POLL_SEC,
            long_poll_timeout=GETUPDATES_LONG_POLL_SEC,
        )
        # ★폴러 생존 스탬프 — 「입력이 없어 조용한 것」과 「폴러가 죽어 조용한 것」은
        #   종전 계기로 구분할 수 없었다(둘 다 로그 0). 이 한 줄이 그 둘을 가른다.
        # last_poll_at 은 성공·실패 모두 갱신한다. last_poll_ok_at 은 성공만,
        # poll_fail_streak 은 연속 실패 수다. 대기 3초와 종료는 그대로다.
        now = time.time()
        if not res or not res.get("ok"):
            _POLL_FAIL_STREAK += 1
            health_mark(last_poll_at=now, poll_fail_streak=_POLL_FAIL_STREAK)
            time.sleep(3)
            continue
        _POLL_FAIL_STREAK = 0
        health_mark(last_poll_at=now, last_poll_ok_at=now, poll_fail_streak=0)
        for upd in res.get("result", []):
            try:
                callback = upd.get("callback_query")
                if callback:
                    handle_telegram_callback(callback)
                    continue
                text = telegram_prompt_from_update(upd)
                if not text:
                    continue
                # ★내구화 먼저, offset 전진은 finally 에서 — 순서가 유실 축의 전부다.
                if consume_language_command(text):
                    continue
                inbox_spool(upd.get("update_id"), "telegram", text)
                preview = text.strip().splitlines()[0][:80]
                print(f">>> [{NAME}] 텔레그램 grok: {preview}", flush=True)
                handle_message_text(text, source="telegram", reply_to=_update_message_id(upd))
            except Exception as exc:  # noqa: BLE001
                print(f"telegram update 처리 실패: {exc}", file=sys.stderr)
            finally:
                # 예외가 나도 전진시킨다 — 안 그러면 독성 메시지 1건이 폴러를 영구 정지시킨다.
                offset = upd["update_id"] + 1
                _write(OFFSET_FILE, offset)


def local_input_enabled():
    return str(LOCAL_INPUT).strip().lower() not in {"", "0", "false", "no", "off", "none"}


def ensure_local_fifo():
    if not local_input_enabled():
        return
    if not hasattr(os, "mkfifo"):
        raise RuntimeError("GRB_LOCAL_INPUT requires os.mkfifo support")
    path = os.path.expanduser(os.path.expandvars(LOCAL_INPUT))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        if not stat.S_ISFIFO(os.stat(path).st_mode):
            raise RuntimeError(f"GRB_LOCAL_INPUT exists but is not a FIFO: {path}")
        return
    os.mkfifo(path, 0o600)


def local_fifo_loop():
    if not local_input_enabled():
        return
    path = os.path.expanduser(os.path.expandvars(LOCAL_INPUT))
    while True:
        try:
            with open(path, encoding="utf-8") as fifo:
                for line in fifo:
                    handle_message_text(line, source="local")
        except Exception as exc:  # noqa: BLE001
            print(f"local input 실패: {exc}", file=sys.stderr)
            time.sleep(2)


def stdin_loop():
    for line in sys.stdin:
        handle_message_text(line, source="local")


def install_thread_dump_handler():
    """★SIGUSR1 → 전 스레드 스택 덤프 (T-260822-028, 제어 노드 채택).

    왜: 2026-08-21 웨지 때 제어 노드이 ★py-spy 부재로 스레드 덤프를 못 떠서, 워커가
      `_execute_with_session` 안 어디서 막혔는지 모른 채 `launchctl kickstart` 로 덮었다.
      그 재기동이 적체분을 지웠다(T-260821-033). 다음 웨지에서 같은 자리에 서지 않으려면
      ★재기동 전에 스택을 뜰 수단이 있어야 한다.

    왜 stdlib 인가: py-spy 상비는 ★새 의존성 도입 축이라 사용자 ack 사안으로 별건 보류다.
      faulthandler 는 표준 라이브러리이고 평시 동작 변화가 0 이다 — 시그널이 올 때만 돈다.

    ★왜 chain=False 인가 (T-260822-034 — 되돌리지 마라):
      최초판은 `chain=True` 였고 주석도 「기존 핸들러를 죽이지 않는다(fail-open)」라고 적혀
      있었다. ★실효는 정반대였다. chain 은 덤프 뒤 ★이전 핸들러로 넘긴다는 뜻인데, 이
      프로세스에는 앞서 등록된 파이썬 SIGUSR1 핸들러가 없다(`signal.signal` 호출 0건 —
      이 파일의 유일한 SIGUSR1 소비자가 여기다). 그러면 chain 대상은 `SIG_DFL` 이고
      ★SIGUSR1 의 기본 처분은 terminate 다. 즉 덤프를 뜨고 나서 브릿지를 죽였다.

      2026-08-22 04:01 라이브 실측: `kill -USR1 26084` → 4스레드 44줄 덤프는 정상 출력,
      그리고 26084 사망 → launchd KeepAlive 가 pid 27930 으로 재기동. 격리 A/B 대조군은
      `chain=True` → rc=158(128+30, SIGUSR1) · `chain=False` → rc=0 생존.

      ★이 훅의 존재 이유가 「재기동 ★전에」 스택을 뜨는 것인데, chain=True 는 뜨는 즉시
      재기동을 강제해 ★보려던 웨지 상태를 파괴한다. 있다고 믿고 쏘기 때문에 없는 것보다
      나쁘다. fail-open 은 「등록 실패해도 브릿지가 돈다」(아래 except)가 담당하지,
      chain 이 담당하는 것이 아니다 — 두 개를 같은 것으로 읽어서 난 사고다.

      되살리려면 먼저 `signal.signal(SIGUSR1, ...)` 소비자를 실제로 만들고,
      test_grb_thread_dump_260822_028.py 의 ★「USR1 후 생존」 단언을 통과시켜라.

    등록 실패해도 브릿지는 그대로 돈다(fail-open) — 그건 아래 except 가 한다.
    """
    try:
        import faulthandler
        import signal

        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"grok bridge thread dump 등록 실패: {exc}", file=sys.stderr)
        return False


def tui_health_watch_tick():
    """Run the shared recovery predicate from the running Grok service.

    Athena/Vulcan do not have an active Claude watchdog. The Grok bridge
    therefore owns this periodic call; recovery decisions stay in the watcher.
    This lane records the existing health stamp without adding notifications.
    """
    if DRY_RUN or CHAT_LANE != "tui" or not bool_env("GRB_TUI_HEALTH_TICK", True):
        return False
    child_env = dict(os.environ)
    child_env.update({
        "GRB_NAME": NAME,
        "GRB_STATE_DIR": STATE_DIR,
        "GRB_TUI_HEALTH_FILE": HEALTH_FILE,
        "GRB_TUI_HEALTH_BRIDGE_PID": str(os.getpid()),
        "GRB_TMUX_SOCKET": TMUX_SOCKET,
        "GRB_TMUX_SESSION": TMUX_SESSION,
        "GRB_TUI_HEALTH_NOTIFY": "/usr/bin/true",
    })
    watcher = env("GRB_TUI_HEALTH_WATCH", "")
    if not watcher:
        return False
    try:
        proc = subprocess.Popen(
            ["bash", watcher], env=child_env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            return proc.wait(timeout=20) == 0
        except subprocess.TimeoutExpired:
            # Only this newly created helper group; never a Grok tmux session.
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            print("grok bridge health watch timed out", file=sys.stderr)
    except OSError as exc:
        print(f"grok bridge health watch unavailable: {type(exc).__name__}", file=sys.stderr)
    return False


def tui_health_watch_ticker(stop_event=None):
    stop_event = stop_event or threading.Event()
    interval = max(5, int_env("GRB_TUI_HEALTH_TICK_INTERVAL", 60))
    # Allow startup and Telegram polling to publish fresh health first.
    while not stop_event.wait(interval):
        tui_health_watch_tick()


def start_workers():
    global _WORKER_THREAD
    _WORKER_THREAD = threading.Thread(
        target=job_worker, daemon=True, name=f"grok-bridge-{NAME}-worker"
    )
    _WORKER_THREAD.start()
    threading.Thread(
        target=health_ticker, daemon=True, name=f"grok-bridge-{NAME}-health"
    ).start()
    if not DRY_RUN and bool_env("GRB_QUESTION_PIN", True):
        threading.Thread(
            target=question_pin_ticker, daemon=True, name=f"grok-bridge-{NAME}-question-pins"
        ).start()
    if CHAT_LANE == "tui" and not DRY_RUN and QUESTION_BUTTONS:
        threading.Thread(
            target=question_buttons_ticker, daemon=True, name=f"grok-bridge-{NAME}-question-buttons"
        ).start()
    if CHAT_LANE == "tui" and not DRY_RUN and bool_env("GRB_TUI_HEALTH_TICK", True):
        threading.Thread(
            target=tui_health_watch_ticker, daemon=True,
            name=f"grok-bridge-{NAME}-tui-health-watch",
        ).start()
    if CHAT_LANE == "tui" and TUI_MIRROR_LOCAL:
        threading.Thread(
            target=tui_local_mirror_ticker,
            daemon=True,
            name=f"grok-bridge-{NAME}-tui-mirror",
        ).start()
        local_print(
            f"grok-bridge[{NAME}] tui local mirror ON "
            f"(interval={TUI_MIRROR_LOCAL_INTERVAL}s) — 터미널 직접 입력분도 폰으로 올린다"
        )
    if CHAT_LANE == "tui" and TUI_CLEAR_WATCH:
        threading.Thread(
            target=tui_local_clear_ticker,
            daemon=True,
            name=f"grok-bridge-{NAME}-tui-clear",
        ).start()
    install_thread_dump_handler()
    health_mark(started_at=time.time())
    local_print(f"grok-bridge[{NAME}] health={HEALTH_FILE} inbox={INBOX_FILE}")
    local_print(f"grok-bridge[{NAME}] thread dump: kill -USR1 {os.getpid()} → 이 로그로 전 스레드 스택")
    if local_input_enabled():
        ensure_local_fifo()
        local_print(f"grok-bridge[{NAME}] local input fifo={LOCAL_INPUT}")
        threading.Thread(target=local_fifo_loop, daemon=True, name=f"grok-bridge-{NAME}-fifo").start()
    if STDIN_INPUT:
        local_print(f"grok-bridge[{NAME}] stdin local input enabled")
        threading.Thread(target=stdin_loop, daemon=True, name=f"grok-bridge-{NAME}-stdin").start()


def start_banner():
    """시작 배너 — ★실제 레인을 찍는다.

    종전엔 레인과 무관하게 `mode=grok-headless` 고정이었다(T-260819-028 제어 노드 실측 ③).
    TUI 로 전환해 놓고도 배너는 headless 라고 말하니, 로그만으로는 어느 레인이 도는지
    확인할 방법이 없었다 — 판정엔 무영향이지만 진단을 정확히 반대로 이끈다.
    """
    lane = CHAT_LANE or "headless"
    mode = f"dry-run-{lane}" if DRY_RUN else f"grok-{lane}"
    return f"grok-bridge[{NAME}] start — chat={CHAT_ID} mode={mode}"


def main():
    print(start_banner())
    note = suggestion_fixture_version_note()
    if note:
        print(note, file=sys.stderr)
    start_workers()
    control = None
    if os.environ.get('AGENT_CONTROL_ENABLED') == '1':
        try:
            from agent_control_adapters import start_control
            control = start_control(env('GRB_NODE', NAME), 'grok', module=globals())
        except ImportError:
            print('[agent-control] optional module unavailable; bridge preserved', file=sys.stderr)
    try:
        telegram_poller()
    finally:
        if control:
            control.close()


if __name__ == "__main__":
    main()
