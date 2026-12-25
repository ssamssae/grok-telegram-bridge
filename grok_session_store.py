"""Grok Build 2.0 이 대화를 담는 SQLite 파일을 읽는다. 2.0.25 의 실제 파일에서 구조를 확인했다.

<그록 홈>/agent-host/sessions/<대화>/session.sqlite
  ItemTable      agentHost:sessionManifest 에 지금 상태의 이름이 JSON 으로 있다.
  cursorDiskKV   agentKv:blob:<이름> 마다 상태나 말이 하나씩 있다.

상태는 protobuf 다. 1번 칸이 되풀이되며 주고받은 말의 이름을 차례로 담는다. 말은 role 과 content 가
있는 JSON 이다. 그록은 훅이 없어도 이 파일을 쓴다. agent-transcripts/<대화>.jsonl 은 훅이 있을 때만 쓴다.

읽기만 한다. 잠겨 있거나 쓰는 중이라 못 읽으면 None 을 준다. 부르는 쪽이 다음에 다시 읽는다.
아직 말 목록에 들지 않은 말(상태의 4번 칸, 답을 기다리는 질문 카드)은 주지 않는다. 다 쓴 말만 준다.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

FILE_NAME = "session.sqlite"

_MESSAGES = 1
_BYTES = 2  # 길이가 앞에 붙는 칸
_FIXED = {1: 8, 5: 4}
_CACHE_SPARE = 64  # 대화가 줄어든 뒤에도 잠깐 들고 있을 말의 수


class SessionStore:
    """대화 하나의 파일. read() 가 모든 말을 agent-transcripts 의 줄 모양으로 준다."""

    def __init__(self, path: Any) -> None:
        self.path = Path(str(path))
        # 말의 이름은 그 내용의 해시다. 한 번 읽은 말은 다시 읽지 않는다.
        self._seen: Dict[bytes, List[Dict[str, Any]]] = {}

    def read(self) -> Optional[List[Dict[str, Any]]]:
        """지금 대화의 모든 줄. 파일이 없거나 잠겼거나 모르는 모양이면 None."""
        try:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("BEGIN")  # 읽는 사이에 그록이 써도 한 시점의 것만 본다
                names = _message_names(db)
                seen = {}
                for name in names:
                    if name not in seen:
                        seen[name] = self._seen.get(name)
                        if seen[name] is None:
                            seen[name] = _records(json.loads(_blob(db, name.hex())))
        except (sqlite3.Error, ValueError, LookupError, TypeError, OSError):
            return None
        spare = [item for item in self._seen.items() if item[0] not in seen][-_CACHE_SPARE:]
        self._seen = dict(spare)
        self._seen.update(seen)
        return [dict(record) for name in names for record in seen[name]]


def _message_names(db: sqlite3.Connection) -> List[bytes]:
    row = db.execute("SELECT value FROM ItemTable WHERE key = 'agentHost:sessionManifest'").fetchone()
    name = json.loads(row[0]).get("latestRootBlobIdHex") if row else None
    if not name:  # 첫 글을 넣기 전에는 상태가 없다
        return []
    return [value for number, value in fields(_blob(db, name)) if number == _MESSAGES]


def _blob(db: sqlite3.Connection, name: str) -> bytes:
    row = db.execute("SELECT value FROM cursorDiskKV WHERE key = ?", ("agentKv:blob:" + name,)).fetchone()
    if row is None:
        raise LookupError(name)
    value = row[0]
    return value.encode("utf-8") if isinstance(value, str) else bytes(value)


def fields(data: bytes) -> Iterator[Tuple[int, bytes]]:
    """protobuf 한 덩이의 칸 번호와 값. 글자가 든 칸만 준다."""
    at = 0
    while at < len(data):
        tag, at = _number(data, at)
        kind = tag & 7
        if kind == 0:
            _, at = _number(data, at)
            continue
        size, at = _number(data, at) if kind == _BYTES else (_FIXED[kind], at)
        if at + size > len(data):
            raise ValueError("truncated field")
        if kind == _BYTES:
            yield tag >> 3, data[at:at + size]
        at += size


def _number(data: bytes, at: int) -> Tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[at]
        value |= (byte & 127) << shift
        at, shift = at + 1, shift + 7
        if byte < 128:
            return value, at


def _records(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    """agent-transcripts 의 줄 모양으로 바꾼다. 도구 결과는 그 파일에 없어서 옛 판의 모양을 쓴다."""
    role, content = message.get("role"), message.get("content")
    blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
    if role == "tool":
        return [{"type": "tool_result", "tool_call_id": block.get("toolCallId")} for block in blocks]
    calls = [
        {"type": "tool_use", "id": block.get("toolCallId"), "name": block.get("toolName"), "input": block.get("args")}
        if block.get("type") == "tool-call" else block
        for block in blocks
    ]
    return [{"role": role, "message": {"content": calls or content}}]


def encode_field(number: int, value: bytes) -> bytes:
    """길이가 앞에 붙는 칸 하나를 만든다. 시험이 같은 구조의 작은 파일을 만들 때 쓴다."""
    return _varint(number << 3 | _BYTES) + _varint(len(value)) + value


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte, value = value & 127, value >> 7
        out.append(byte | (128 if value else 0))
        if not value:
            return bytes(out)
