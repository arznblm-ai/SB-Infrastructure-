#!/usr/bin/env python3
"""
Krisp → Obsidian
Читает callinfo.json из Krisp, создаёт заметки в Obsidian vault,
затем подтягивает транскрипт из Krisp MCP (ждёт обработки до 10 минут).
Формат имени: {meeting} название – YYYY-MM-DD.md
"""

import base64
import fcntl
from contextlib import contextmanager
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# ── Настройки ────────────────────────────────────────────────────────────────

KRISP_CALLINFO    = Path.home() / "Library/Application Support/Krisp/callinfo.json"
VAULT_MEETINGS    = Path("/Users/anton/AI AGENT FOLDER/Second Brain/transcripts")
TOKEN_FILE        = Path.home() / ".claude/krisp_token.json"
# Статус здоровья синка (ok | auth_error | reauth_soon). Едет Syncthing'ом на VPS,
# там его читает watchdog Аси и пишет Антону в TG. Секретов в файле нет.
HEALTH_FILE       = Path("/Users/anton/AI AGENT FOLDER/Second Brain/infrastructure/Krisp to obsidian/health/krisp-health.json")
REAUTH_WARN_DAYS  = 30  # refresh_token истекает ближе — статус reauth_soon
_LAST_MCP_OK      = False  # последний mcp_call получил HTTP 200 (для --check-auth)

KRISP_ENV_FILE = os.path.expanduser("~/.config/second-brain/krisp.env")


def _load_krisp_env(path: str = KRISP_ENV_FILE) -> None:
    """Подгружает KEY=value из krisp.env в os.environ (уже заданные переменные не трогает)."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and not os.environ.get(key):
            os.environ[key] = value


_load_krisp_env()

OAUTH_CLIENT_ID     = os.environ.get("KRISP_CLIENT_ID", "")
OAUTH_CLIENT_SECRET = os.environ.get("KRISP_CLIENT_SECRET", "")
TOKEN_ENDPOINT      = "https://api.krisp.ai/platform/v1/oauth2/token"
MCP_URL             = "https://mcp.krisp.ai/mcp"

# Звонки с такими именами пропускать (автогенерированные Krisp без реального названия)
SKIP_NAME_PATTERNS = [
    r"^\d{1,2}:\d{2} [AP]M - .+ meeting ",
]

# Сколько раз пытаться получить транскрипт из MCP (раз в 60 сек)
MCP_RETRY_COUNT    = 10
MCP_RETRY_INTERVAL = 60  # секунд
HTTP_TIMEOUT       = 30  # секунд
STALE_PENDING_RETRY_DAYS = 3
CALLINFO_LOOKBACK_DAYS = 7
MCP_MATCH_MAX_TIME_DELTA_SEC = 45 * 60

# Generic-имя не разрезолвилось через MCP (облако ещё не отдало встречу):
# через сколько минут после начала звонка всё равно создать заметку,
# чтобы встреча попала в retry-конвейер и в Meeting Notes, а не потерялась молча.
GENERIC_FALLBACK_MINUTES = 45
# ...но только для звонков длиннее порога — отсекаем случайные подключения.
GENERIC_FALLBACK_MIN_DURATION_SEC = 600

TRANSCRIPT_LOADING_PLACEHOLDER = "_Транскрипт загружается из Krisp..._"
TRANSCRIPT_MISSING_PLACEHOLDER = "_Транскрипт не получен. Откройте Krisp и скопируйте вручную._"

NOTE_FILENAME_RE = re.compile(r"^\{meeting\} (.+) – \d{4}-\d{2}-\d{2}$")
NOTE_BOLD_KRISP_ID_RE = re.compile(r"^\*\*Krisp ID:\*\* `([^`]+)`", re.MULTILINE)
NOTE_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


# ── SSL контекст ──────────────────────────────────────────────────────────────

def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.load_verify_locations("/etc/ssl/cert.pem")
    return ctx


# ── OAuth токен ───────────────────────────────────────────────────────────────

def _atomic_write_text(path: Path, text: str, mode: int = 0o600):
    """tmp-файл в той же папке + os.replace: читатель никогда не видит полуфайл."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _safe_err(e: BaseException) -> str:
    """Тип ошибки без тела ответа/секретов: HTTPError → код, остальное → имя класса."""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTPError {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"URLError {type(e.reason).__name__}"
    if isinstance(e, KeyError):
        return f"KeyError {e.args[0] if e.args else ''}".strip()  # имя поля, не значение
    return type(e).__name__


def write_health(status: str, detail: str = "", mark_ok: bool = False):
    """Пишет health-файл атомарно. since меняется только при смене статуса.
    Сбой записи не валит синк — только строка в лог."""
    try:
        prev = json.loads(HEALTH_FILE.read_text(encoding="utf-8")) if HEALTH_FILE.exists() else {}
        if not isinstance(prev, dict):
            prev = {}
    except Exception:
        prev = {}
    now = _now_iso()
    same = prev.get("status") == status and prev.get("since")
    # тот же статус и detail — переписываем не чаще раза в 6 ч: файл в vault, его коммитит git-sync каждые 5 мин
    try:
        fresh = datetime.now(tz=timezone.utc) - datetime.fromisoformat(prev.get("updated_at", "")) < timedelta(hours=6)
    except Exception:
        fresh = False
    if same and prev.get("detail", "") == (detail or "")[:200] and fresh:
        return
    data = {
        "status":     status,
        "since":      prev["since"] if same else now,
        "last_ok":    now if mark_ok else prev.get("last_ok"),
        "detail":     (detail or "")[:200],
        "updated_at": now,
        "host":       socket.gethostname(),
    }
    try:
        _atomic_write_text(HEALTH_FILE, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o644)
    except Exception as e:
        print(f"  [health] не удалось записать {HEALTH_FILE.name}: {_safe_err(e)}")
    if status != prev.get("status"):
        print(f"  [health] статус: {prev.get('status') or '—'} → {status}" + (f" ({detail})" if detail else ""))


def reauth_soon_detail(token: dict) -> Optional[str]:
    """Если refresh_token истекает ближе REAUTH_WARN_DAYS — текст для detail, иначе None."""
    raw = token.get("refresh_token_expires_at") or ""
    if not raw:
        return None
    try:
        exp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    left = exp - datetime.now(tz=timezone.utc)
    if left.total_seconds() < REAUTH_WARN_DAYS * 86400:
        return f"refresh_token истекает {exp.astimezone().date().isoformat()} — нужна переавторизация"
    return None


def load_token() -> dict:
    if TOKEN_FILE.exists():
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    return {}


def save_token(token: dict):
    _atomic_write_text(TOKEN_FILE, json.dumps(token, indent=2), mode=0o600)


def refresh_access_token(token: dict) -> dict:
    """Обновляет access_token через refresh_token."""
    if not OAUTH_CLIENT_ID or not OAUTH_CLIENT_SECRET:
        raise RuntimeError(f"KRISP_CLIENT_ID/KRISP_CLIENT_SECRET not set: add them to {KRISP_ENV_FILE} (KEY=value) or the environment before refreshing Krisp tokens.")
    data = urllib.parse.urlencode({
        "grant_type":    "refresh_token",
        "refresh_token": token["refresh_token"],
        "client_id":     OAUTH_CLIENT_ID,
    }).encode()
    credentials = base64.b64encode(f"{OAUTH_CLIENT_ID}:{OAUTH_CLIENT_SECRET}".encode()).decode()
    req = urllib.request.Request(TOKEN_ENDPOINT, data=data, method="POST")
    req.add_header("Authorization", f"Basic {credentials}")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, context=_ssl_ctx(), timeout=HTTP_TIMEOUT) as resp:
        new_token = json.loads(resp.read())
    if "refresh_token" not in new_token and token.get("refresh_token"):
        new_token["refresh_token"] = token["refresh_token"]
    if "refresh_token_expires_at" not in new_token and token.get("refresh_token_expires_at"):
        new_token["refresh_token_expires_at"] = token["refresh_token_expires_at"]
    save_token(new_token)
    print("  [MCP] токен обновлён")
    return new_token


def get_access_token() -> Optional[str]:
    """access_token или None. Сбой refresh больше не глотается молча (кейс 23.09–17.10):
    строка в лог + статус auth_error, старый токен не возвращаем."""
    try:
        token = load_token()
    except Exception as e:
        print(f"  [MCP] не читается {TOKEN_FILE.name}: {_safe_err(e)}")
        write_health("auth_error", f"token file unreadable: {_safe_err(e)}")
        return None
    if not token:
        print("  [MCP] токен не найден — запустите krisp_oauth.py")
        write_health("auth_error", "token file missing")
        return None
    # Проверяем срок действия с запасом 5 минут
    expires_at = token.get("expires_at", "")
    if expires_at:
        try:
            exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            needs_refresh = (exp - datetime.now(tz=timezone.utc)).total_seconds() < 300
        except (ValueError, AttributeError) as e:
            print(f"  [MCP] не разобрать expires_at ({_safe_err(e)}) — пробую refresh")
            needs_refresh = True
        if needs_refresh:
            try:
                token = refresh_access_token(token)
            except Exception as e:
                print(f"  [MCP] ✗ refresh токена не удался: {_safe_err(e)}")
                write_health("auth_error", f"refresh failed: {_safe_err(e)}")
                return None
    access = token.get("access_token")
    if not access:
        print("  [MCP] в токене нет access_token — запустите krisp_oauth.py")
        write_health("auth_error", "no access_token in token file")
        return None
    return access


# ── MCP запросы ───────────────────────────────────────────────────────────────

def mcp_call(method: str, arguments: dict) -> Optional[dict]:
    global _LAST_MCP_OK
    _LAST_MCP_OK = False
    access_token = get_access_token()
    if not access_token:
        return None

    payload = json.dumps({
        "jsonrpc": "2.0",
        "id":      1,
        "method":  "tools/call",
        "params":  {"name": method, "arguments": arguments},
    }).encode()

    req = urllib.request.Request(MCP_URL, data=payload, method="POST")
    req.add_header("Authorization",  f"Bearer {access_token}")
    req.add_header("Content-Type",   "application/json")
    req.add_header("Accept",         "application/json, text/event-stream")
    req.add_header("User-Agent",     "curl/8.7.1")

    try:
        with urllib.request.urlopen(req, context=_ssl_ctx(), timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read().decode()
    except urllib.error.HTTPError as e:
        print(f"  [MCP] HTTP ошибка {e.code}")
        if e.code in (401, 403):
            write_health("auth_error", f"MCP {e.code}")
        return None
    except Exception as e:
        print(f"  [MCP] ошибка соединения: {e}")
        return None

    # MCP ответил → синк жив; но если refresh_token скоро истечёт — reauth_soon
    _LAST_MCP_OK = True
    try:
        soon = reauth_soon_detail(load_token())
    except Exception:
        soon = None
    write_health("reauth_soon" if soon else "ok", soon or "", mark_ok=True)

    # SSE формат: ищем строку "data: {...}"
    for line in raw.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return None


def generate_meeting_title(mcp_name: str, key_points: list[str]) -> Optional[str]:
    """Возвращает локально очищенное MCP-название без внешних LLM/API."""
    if not mcp_name:
        return None
    title = re.sub(r'[<>:"/\\|?*\n\r\t]', " ", mcp_name)
    title = re.sub(r"\s+", " ", title).strip()
    return title if title else None


def note_is_pending(content: str) -> bool:
    return (
        TRANSCRIPT_LOADING_PLACEHOLDER in content
        or TRANSCRIPT_MISSING_PLACEHOLDER in content
        or extract_frontmatter_value(content, "transcript_source") == "local-whisper-tiny"
    )


def extract_frontmatter_value(content: str, field: str) -> Optional[str]:
    match = re.search(rf"(?m)^{re.escape(field)}:\s*(.+)$", content)
    if not match:
        return None
    value = match.group(1).strip().strip('"').strip("'")
    return value or None


def extract_note_ids(content: str) -> tuple[Optional[str], Optional[str]]:
    call_id = extract_frontmatter_value(content, "krisp_call_id")
    mcp_id = (
        extract_frontmatter_value(content, "krisp_mcp_id")
        or extract_frontmatter_value(content, "krisp_id")
    )

    if not call_id:
        match = NOTE_BOLD_KRISP_ID_RE.search(content)
        if match:
            call_id = match.group(1).strip()

    return call_id, mcp_id


def extract_note_title_from_path(filepath: Path) -> str:
    match = NOTE_FILENAME_RE.match(filepath.stem)
    return match.group(1) if match else filepath.stem


def note_score(filepath: Path, content: str) -> tuple[int, int, str]:
    score = 0
    if "## Ключевые моменты" in content:
        score += 60
    if "## Action Items" in content:
        score += 20
    if "## Транскрипт" in content and not note_is_pending(content):
        score += 40
    elif TRANSCRIPT_MISSING_PLACEHOLDER in content:
        score += 10
    elif TRANSCRIPT_LOADING_PLACEHOLDER in content:
        score += 5

    if not should_skip(extract_note_title_from_path(filepath)):
        score += 15

    return score, -len(filepath.name), filepath.name


def choose_best_note_path(paths: list[Path]) -> Optional[Path]:
    unique_paths = sorted({path for path in paths}, key=lambda p: p.name)
    if not unique_paths:
        return None

    best_path = unique_paths[0]
    best_key = (-1, 0, "")
    for path in unique_paths:
        try:
            content = path.read_text(encoding="utf-8")
        except Exception:
            content = ""
        key = note_score(path, content)
        if key > best_key:
            best_path = path
            best_key = key
    return best_path


def build_note_index(notes_dir: Path) -> dict[str, dict[str, list[Path]]]:
    index = {"call_ids": {}, "mcp_ids": {}}
    for filepath in notes_dir.glob("*.md"):
        try:
            content = filepath.read_text(encoding="utf-8")
        except Exception:
            continue

        call_id, mcp_id = extract_note_ids(content)
        if call_id:
            index["call_ids"].setdefault(call_id, []).append(filepath)
        if mcp_id:
            index["mcp_ids"].setdefault(mcp_id, []).append(filepath)
    return index


@contextmanager
def note_write_lock():
    """Both local importers must select and update the same note under one lock."""
    directory = Path.home() / ".krisp-obsidian"
    directory.mkdir(exist_ok=True)
    with (directory / "notes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def find_existing_note_path(
    call: dict,
    filepath: Path,
    note_index: dict[str, dict[str, list[Path]]],
) -> Path:
    candidates = []

    call_id = call.get("call_id")
    if call_id:
        candidates.extend(note_index["call_ids"].get(call_id, []))

    mcp_id = call.get("_mcp_id")
    if mcp_id:
        candidates.extend(note_index["mcp_ids"].get(mcp_id, []))

    if filepath.exists():
        candidates.append(filepath)

    return choose_best_note_path(candidates) or filepath


def extract_key_points(doc_text: str) -> list[str]:
    """Извлекает пункты из секции Key Points / Ключевые моменты."""
    points = []
    in_section = False
    for line in doc_text.split("\n"):
        if re.search(r"##\s*(Key Points|Ключевые моменты)", line):
            in_section = True
            continue
        if in_section:
            if line.startswith("#"):
                break
            stripped = line.strip().lstrip("- ").strip("*").strip()
            if stripped:
                points.append(stripped)
    return points


def mcp_search_meetings(date_str: str) -> list[dict]:
    """Возвращает список встреч за указанную дату с временем начала."""
    result = mcp_call("search_meetings", {
        "query": date_str,
        "limit": 50,
    })
    if not result:
        return []

    meetings = []
    for item in result.get("result", {}).get("content", []):
        text = item.get("text", "")
        if "meeting_id:" not in text:
            continue
        lines = text.split("\n")
        # Имя и время из строки "## Name (2026-03-27T12:06:05+03:00)"
        header = lines[0].lstrip("# ")
        name = header.split(" (")[0].strip()
        start_time = None
        m = re.search(r"\((\d{4}-\d{2}-\d{2}T[\d:+\-.]+)\)", header)
        if m:
            try:
                start_time = datetime.fromisoformat(m.group(1))
            except ValueError:
                pass
        mid   = next((l.split(": ")[1].strip() for l in lines if "meeting_id:" in l), None)
        ready = "uploaded" in text
        if mid:
            if start_time is not None and start_time.date().isoformat() != date_str:
                continue
            meetings.append({"name": name, "id": mid, "transcript_ready": ready, "start_time": start_time})
    return meetings


def mcp_get_document(meeting_id: str) -> Optional[str]:
    """Возвращает полный текст документа встречи."""
    result = mcp_call("get_multiple_documents", {"ids": [meeting_id]})
    if not result:
        return None
    for item in result.get("result", {}).get("content", []):
        text = item.get("text", "")
        if text.strip():
            return text
    return None


# ── Парсинг документа MCP ─────────────────────────────────────────────────────

def extract_section(text: str, header: str) -> str:
    """Извлекает содержимое секции (H1 или H2)."""
    for prefix in ["# ", "## "]:
        pattern = rf"{re.escape(prefix)}{re.escape(header)}\n(.*?)(?=\n#{1,2} |\Z)"
        m = re.search(pattern, text, re.DOTALL)
        if m:
            return m.group(1).strip()
    return ""


def has_real_transcript(text: str) -> bool:
    """Секция «Транскрипт» содержит реальный текст, а не плейсхолдер.

    Работает и для заметки целиком, и для собранной MCP-секции.
    """
    body = extract_section(text, "Транскрипт")
    if not body:
        return False
    return (
        TRANSCRIPT_LOADING_PLACEHOLDER not in body
        and TRANSCRIPT_MISSING_PLACEHOLDER not in body
    )


def build_mcp_transcript_section(doc_text: str) -> str:
    transcript = extract_section(doc_text, "Transcript")
    key_points = extract_section(doc_text, "Key Points")
    action_items = extract_section(doc_text, "Action Items")

    parts = []
    if key_points:
        parts.append(f"## Ключевые моменты\n\n{key_points}")
    if action_items and "No Action Item" not in action_items:
        parts.append(f"## Action Items\n\n{action_items}")
    if transcript:
        parts.append(f"## Транскрипт\n\n{transcript}")
    return "\n\n".join(parts)


def upsert_frontmatter_field(content: str, field: str, value: str) -> str:
    if not value:
        return content

    trailing_newline = content.endswith("\n")
    lines = content.splitlines()
    if lines and lines[0] == "---":
        try:
            end_idx = lines.index("---", 1)
        except ValueError:
            end_idx = -1

        if end_idx != -1:
            for idx in range(1, end_idx):
                if lines[idx].startswith(f"{field}:"):
                    lines[idx] = f"{field}: {value}"
                    break
            else:
                lines.insert(end_idx, f"{field}: {value}")

            updated = "\n".join(lines)
            return updated + ("\n" if trailing_newline else "")

    base = content.lstrip("\n")
    updated = f"---\n{field}: {value}\n---\n\n{base}"
    if trailing_newline and not updated.endswith("\n"):
        updated += "\n"
    return updated


def ensure_note_metadata(filepath: Path, call_id: str = "", mcp_id: str = "") -> bool:
    if not filepath.exists():
        return True

    content = filepath.read_text(encoding="utf-8")
    existing_call_id = extract_frontmatter_value(content, "krisp_call_id")
    if call_id and existing_call_id and existing_call_id != call_id:
        print(
            f"  ⚠ WARN: отказ обновлять {filepath.name}: "
            f"krisp_call_id={existing_call_id} не совпадает с {call_id}"
        )
        return False

    updated = content
    if call_id:
        updated = upsert_frontmatter_field(updated, "krisp_call_id", call_id)
    if mcp_id:
        updated = upsert_frontmatter_field(updated, "krisp_mcp_id", mcp_id)

    if updated != content:
        filepath.write_text(updated, encoding="utf-8")
        sync_note_timestamp(filepath)
    return True


def set_transcript_source(filepath: Path, source: str):
    if not filepath.exists():
        return

    content = filepath.read_text(encoding="utf-8")
    updated = upsert_frontmatter_field(content, "transcript_source", source)
    if updated != content:
        filepath.write_text(updated, encoding="utf-8")
        sync_note_timestamp(filepath)


def pick_ai_title_filepath(filepath: Path, ai_title: str, date_str: str) -> Path:
    filename = f"{{meeting}} {clean_name_for_filename(ai_title)} – {date_str}.md"
    return filepath.parent / filename


def move_note_if_needed(filepath: Path, target_filepath: Path) -> Path:
    if target_filepath == filepath:
        return filepath
    if target_filepath.exists():
        return target_filepath
    if filepath.exists():
        filepath.rename(target_filepath)
    return target_filepath


def extract_note_date(path: Path) -> Optional[str]:
    match = NOTE_DATE_RE.search(path.name)
    return match.group(1) if match else None


def should_retry_pending_note(filepath: Path, content: str) -> bool:
    if not note_is_pending(content):
        return False

    date_str = (
        extract_frontmatter_value(content, "date")
        or extract_note_date(filepath)
    )
    if not date_str:
        return True

    try:
        note_date = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
    except ValueError:
        return True

    age_days = (datetime.now().date() - note_date).days
    return age_days <= STALE_PENDING_RETRY_DAYS


def sync_note_timestamp(filepath: Path, explicit_date: Optional[str] = None):
    if filepath.parent.name == "transcripts":
        now = datetime.now()
        os.utime(filepath, (now.timestamp(), now.timestamp()))
        timestamp = now.strftime("%m/%d/%Y %H:%M:%S")
        subprocess.run(
            ["/usr/bin/SetFile", "-d", timestamp, str(filepath)],
            check=False,
            capture_output=True,
        )
        return
    date_str = explicit_date or extract_note_date(filepath)
    if not date_str or not filepath.exists():
        return
    timestamp = datetime.strptime(date_str, "%Y-%m-%d").replace(
        hour=12, minute=0, second=0, microsecond=0
    ).timestamp()
    os.utime(filepath, (timestamp, timestamp))


# ── Сопоставление встречи ─────────────────────────────────────────────────────

def meeting_within_time_guard(
    call_time: Optional[datetime],
    meeting: dict,
) -> bool:
    if call_time is None or meeting.get("start_time") is None:
        return True
    delta = abs((meeting["start_time"] - call_time).total_seconds())
    return delta <= MCP_MATCH_MAX_TIME_DELTA_SEC


def call_start_for_matching(call: dict) -> Optional[datetime]:
    record_time = call.get("date")
    if record_time is None:
        return None
    duration = max(float(call.get("duration_sec") or 0), 0.0)
    return record_time - timedelta(seconds=duration) if duration else record_time


def best_match(
    call_time: Optional[datetime],
    call_name: str,
    meetings: list[dict],
    allow_name_fallback: bool = True,
) -> Optional[dict]:
    """
    Сопоставляет встречу по времени начала (приоритет) или по имени.
    Допуск по времени: ±30 минут.
    """
    if not meetings:
        return None

    # Временной guard применяется до любых fallback-эвристик. Иначе одна
    # встреча за день или случайное совпадение слов может выбрать чужой звонок.
    meetings = [
        meeting
        for meeting in meetings
        if meeting_within_time_guard(call_time, meeting)
    ]
    if not meetings:
        return None

    # 1. Сопоставление по времени — самый надёжный способ
    if call_time is not None:
        timed = [(m, abs((m["start_time"] - call_time).total_seconds()))
                 for m in meetings if m["start_time"] is not None]
        if timed:
            timed.sort(key=lambda x: x[1])
            closest, delta = timed[0]
            if delta <= 1800:  # в пределах 30 минут
                return closest

    # Generic-имена содержат только время/приложение. Для них fallback по
    # количеству встреч или словам опасен: соседний звонок того же приложения
    # может получить чужой MCP ID и "поглотить" исходную pending-заметку.
    if not allow_name_fallback:
        return None

    # 2. Fallback: одна встреча за день — только когда у кандидата нет времени.
    # При известном времени этот fallback уже приводил к выбору соседнего звонка.
    if (
        len(meetings) == 1
        and (call_time is None or meetings[0].get("start_time") is None)
    ):
        return meetings[0]

    # 3. Fallback: совпадение по словам (≥20%)
    call_words = set(re.sub(r"[^\w\s]", "", call_name.lower()).split())
    best, best_score = None, 0
    for m in meetings:
        mcp_words = set(re.sub(r"[^\w\s]", "", m["name"].lower()).split())
        overlap = len(call_words & mcp_words) / max(len(call_words | mcp_words), 1)
        if overlap > best_score:
            best, best_score = m, overlap
    if best and best_score >= 0.2:
        return best

    return None


# ── Обновление заметки транскриптом из MCP ────────────────────────────────────

def inject_mcp_content(filepath: Path, mcp_section: str):
    """Заменяет блок от ## Ключевые моменты / ## Транскрипт до конца файла.

    Инвариант: заметка с реальным транскриптом никогда не перезаписывается
    заглушкой или секцией без транскрипта — разрешён только апгрейд
    (плейсхолдер → реальный транскрипт), даунгрейд запрещён.
    """
    if not filepath.exists():
        filepath.write_text(mcp_section + "\n", encoding="utf-8")
        return
    content = filepath.read_text(encoding="utf-8")

    if has_real_transcript(content) and not has_real_transcript(mcp_section):
        print(f"  [MCP] пропускаю: заметка уже содержит транскрипт — {filepath.name}")
        return

    # Ищем где начинается старый транскрипт/summary блок
    cut_markers = ["## Ключевые моменты", "## Action Items", "## Транскрипт", "## Summary"]
    cut_pos = len(content)
    for marker in cut_markers:
        idx = content.find(marker)
        if idx != -1 and idx < cut_pos:
            cut_pos = idx

    header = content[:cut_pos].rstrip()
    new_content = header + "\n\n" + mcp_section + "\n"
    filepath.write_text(new_content, encoding="utf-8")
    sync_note_timestamp(filepath)


# ── Основная логика ───────────────────────────────────────────────────────────

def parse_krisp_date(date_obj) -> Optional[datetime]:
    if isinstance(date_obj, dict) and "$$date" in date_obj:
        return datetime.fromtimestamp(date_obj["$$date"] / 1000, tz=timezone.utc).astimezone()
    return None


def parse_krisp_epoch(date_obj) -> Optional[datetime]:
    """Parse Krisp's nested millisecond timestamp fields."""
    return parse_krisp_date(date_obj)


def parse_call_start(call_name: str, updated_at: Optional[datetime]) -> Optional[datetime]:
    """Recover the actual meeting start embedded in Krisp's call title.

    ``record.date`` is a write/update timestamp, not the meeting time. Krisp
    titles commonly start with ``11:31 AM - ... December 6``; use that date
    and time for audio matching, while keeping ``record.date`` for freshness.
    """
    if not updated_at:
        return None
    match = re.match(
        r"^(\d{1,2}:\d{2}\s*[AP]M)\s*[-–—]\s*.*?\b"
        r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})(?:,?\s+(\d{4}))?\s*$",
        call_name,
        re.IGNORECASE,
    )
    if not match:
        return None
    clock, month_name, day, explicit_year = match.groups()
    month = datetime.strptime(month_name.title(), "%B").month
    years = [int(explicit_year)] if explicit_year else [updated_at.year - 1, updated_at.year, updated_at.year + 1]
    candidates = []
    for year in years:
        try:
            parsed = datetime.strptime(f"{year}-{month}-{int(day)} {clock.upper()}", "%Y-%m-%d %I:%M %p")
            candidates.append(parsed.replace(tzinfo=updated_at.tzinfo))
        except ValueError:
            continue
    return min(candidates, key=lambda dt: abs((dt - updated_at).total_seconds())) if candidates else None


def clean_name_for_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\n\r\t]', " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name.replace("{", "").replace("}", "")
    if len(name) > 60:
        name = name[:60].rstrip()
    return name


def should_skip(call_name: str) -> bool:
    return any(re.search(p, call_name) for p in SKIP_NAME_PATTERNS)


def generic_fallback_due(call: dict) -> bool:
    """Пора ли создать заметку для generic-имени, которое MCP так и не разрезолвил."""
    if call["date"] is None:
        return False
    if (call.get("duration_sec") or 0) < GENERIC_FALLBACK_MIN_DURATION_SEC:
        return False
    age_min = (datetime.now(tz=call["date"].tzinfo) - call["date"]).total_seconds() / 60
    return age_min >= GENERIC_FALLBACK_MINUTES


def format_duration(seconds: int) -> str:
    if not seconds:
        return ""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}ч {m}мин" if h else f"{m}мин"


def read_callinfo() -> list[dict]:
    if not KRISP_CALLINFO.exists():
        return []

    calls_by_key = {}
    with open(KRISP_CALLINFO, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            data      = record.get("data") or {}
            call_name = data.get("callName")
            if not call_name:
                continue
            date = parse_krisp_date(record.get("date"))
            data_start = next(
                (parse_krisp_epoch(data.get(field)) for field in
                 ("usageStartedAt", "createdAt", "spkUsageStartedAt")
                 if parse_krisp_epoch(data.get(field)) is not None),
                None,
            )
            data_end = parse_krisp_epoch(data.get("usageEndedAt"))
            call_start = data_start or parse_call_start(call_name, date)
            if date is not None:
                age_days = (datetime.now().date() - date.date()).days
                if age_days > CALLINFO_LOOKBACK_DAYS:
                    continue
            call_id = data.get("callId", "")
            key = call_id or f"{call_name}|{date.isoformat() if date else 'unknown'}"
            previous = calls_by_key.get(key, {})
            # Later updates sometimes replace the dated title with a resolved
            # name. Keep the start recovered from an earlier revision.
            call_start = call_start or previous.get("call_start")
            call_end = data_end or previous.get("call_end")
            # Keep date as the meeting end: cloud matching and generic retry
            # consumers rely on date - duration being the start.
            event_date = call_end or date
            date_str = event_date.strftime("%Y-%m-%d") if event_date else "unknown"
            transcript = data.get("transcript") or {}
            calls_by_key[key] = {
                "call_name":         call_name,
                "date":              event_date,
                "updated_at":        date,
                "call_start":        call_start,
                "call_end":          call_end,
                "date_str":          date_str,
                "call_id":           call_id,
                "asr_stream_id":     data.get("asrStreamId", ""),
                "app_name":          data.get("appName", ""),
                "duration_sec":      data.get("meetingDuration", 0),
                "transcript_status": transcript.get("status", ""),
                "transcript_lines":  transcript.get("transcriptContent") or [],
                "meeting_notes":     (transcript.get("meetingNotes") or {}).get("notes"),
            }
    return list(calls_by_key.values())


def build_note_text(call: dict) -> str:
    date_str  = call["date_str"]
    time_str  = call["date"].strftime("%H:%M") if call["date"] else ""
    duration  = format_duration(call["duration_sec"])
    app       = call["app_name"].replace(".us", "").replace(".app", "").capitalize()

    meta = [f"**Дата:** {date_str} {time_str}".strip()]
    if duration:
        meta.append(f"**Длительность:** {duration}")
    if app:
        meta.append(f"**Приложение:** {app}")
    if call["call_id"]:
        meta.append(f"**Krisp ID:** `{call['call_id']}`")

    frontmatter = [
        "---",
        "tags:",
        "  - type/meeting",
        f"date: {date_str}",
        "status: active",
        "source: krisp",
    ]
    if call["call_id"]:
        frontmatter.append(f"krisp_call_id: {call['call_id']}")
    if call.get("_mcp_id"):
        frontmatter.append(f"krisp_mcp_id: {call['_mcp_id']}")
    frontmatter.append("---")

    return (
        "\n".join(frontmatter)
        + "\n\n"
        f"# {call['call_name']}\n\n"
        f"### [[{date_str}]]\n\n"
        + "\n".join(meta)
        + f"\n\n## Транскрипт\n\n{TRANSCRIPT_LOADING_PLACEHOLDER}\n"
    )


def fetch_and_inject_transcript(call: dict, filepath: Path) -> tuple[bool, Path]:
    """
    Ищет встречу в MCP и вставляет транскрипт в заметку.
    Повторяет попытки MCP_RETRY_COUNT раз с интервалом MCP_RETRY_INTERVAL сек.
    Возвращает True если транскрипт успешно получен.
    """
    date_str = call["date_str"]

    for attempt in range(1, MCP_RETRY_COUNT + 1):
        print(f"  [MCP] попытка {attempt}/{MCP_RETRY_COUNT} — ищу «{call['call_name']}»...")

        meetings = mcp_search_meetings(date_str)
        known_mcp_id = call.get("_mcp_id")
        if known_mcp_id:
            # После первичного резолва держимся за конкретный MCP ID. Иначе при
            # временном исчезновении встречи из поиска retry может выбрать
            # соседний звонок и переименовать pending-заметку под него.
            pinned_match = next(
                (m for m in meetings if m["id"] == known_mcp_id),
                None,
            )
            if pinned_match and not meeting_within_time_guard(
                call_start_for_matching(call), pinned_match
            ):
                print(
                    f"  ⚠ WARN: MCP-встреча «{pinned_match['name']}» отклонена: "
                    f"разница времени больше 45 минут"
                )
                call.pop("_mcp_id", None)
                match = None
            else:
                match = pinned_match
        else:
            match = best_match(
                call_start_for_matching(call),
                call["call_name"],
                meetings,
                allow_name_fallback=not should_skip(call["call_name"]),
            )

        if not match:
            print(f"  [MCP] встреча не найдена в облаке Krisp, жду {MCP_RETRY_INTERVAL}с...")
            time.sleep(MCP_RETRY_INTERVAL)
            continue

        if not match["transcript_ready"]:
            print(f"  [MCP] найдена «{match['name']}», транскрипт ещё обрабатывается...")
            time.sleep(MCP_RETRY_INTERVAL)
            continue

        doc_text = mcp_get_document(match["id"])
        if not doc_text:
            print("  [MCP] не удалось получить документ")
            time.sleep(MCP_RETRY_INTERVAL)
            continue

        mcp_section = build_mcp_transcript_section(doc_text)
        if not mcp_section:
            print("  [MCP] документ пустой")
            time.sleep(MCP_RETRY_INTERVAL)
            continue

        # Используем локально очищенное MCP-название без внешних LLM/API.
        key_points = extract_key_points(doc_text)
        ai_title = generate_meeting_title(match["name"], key_points)
        with note_write_lock():
            source_filepath = filepath
            filepath_message = ""
            if ai_title:
                new_filepath = pick_ai_title_filepath(filepath, ai_title, call["date_str"])
                old_filepath = filepath
                filepath = move_note_if_needed(filepath, new_filepath)
                if filepath != old_filepath:
                    if filepath.exists() and filepath == new_filepath and old_filepath.exists():
                        filepath_message = (
                            f"  [MCP] использую существующую заметку → «{ai_title}»"
                        )
                    else:
                        filepath_message = f"  [MCP] переименовано → «{ai_title}»"

            if not ensure_note_metadata(
                filepath,
                call.get("call_id", ""),
                match["id"],
            ):
                if source_filepath.exists():
                    filepath = source_filepath
                if call.get("_mcp_id") == match["id"]:
                    call.pop("_mcp_id", None)
                print(
                    f"  ⚠ WARN: MCP-матч «{match['name']}» отклонён как чужая "
                    f"заметка, жду {MCP_RETRY_INTERVAL}с..."
                )
            else:
                if filepath_message:
                    print(filepath_message)
                inject_mcp_content(filepath, mcp_section)
                set_transcript_source(filepath, "krisp-mcp")
                print(f"  [MCP] транскрипт вставлен из «{match['name']}»")
                return True, filepath

        time.sleep(MCP_RETRY_INTERVAL)

    # Все попытки исчерпаны
    with note_write_lock():
        if filepath.exists() and has_real_transcript(filepath.read_text(encoding="utf-8")):
            # Локальный (parakeet/whisper) транскрипт уже на месте — заглушкой не затирать.
            print(f"  [MCP] пропускаю: заметка уже содержит транскрипт — {filepath.name}")
            return False, filepath
        if not ensure_note_metadata(
            filepath,
            call.get("call_id", ""),
            call.get("_mcp_id", ""),
        ):
            return False, filepath
        inject_mcp_content(
            filepath,
            f"## Транскрипт\n\n{TRANSCRIPT_MISSING_PLACEHOLDER}"
        )
        return False, filepath


def main():
    VAULT_MEETINGS.mkdir(parents=True, exist_ok=True)

    calls = read_callinfo()
    if not calls:
        print("Звонков в Krisp не найдено.")
        return

    created = skipped = skipped_auto = 0
    # Кэш MCP-встреч по дате и уже обработанные MCP ID (против дублей)
    mcp_cache: dict = {}
    processed_mcp_ids: set = set()

    for call in calls:
        generic_fallback = False
        if should_skip(call["call_name"]):
            # Generic-имя: пробуем найти встречу в MCP по времени
            if call["date"] is not None:
                if call["date_str"] not in mcp_cache:
                    mcp_cache[call["date_str"]] = mcp_search_meetings(call["date_str"])
                mcp_match = best_match(
                    call_start_for_matching(call),
                    call["call_name"],
                    mcp_cache[call["date_str"]],
                    allow_name_fallback=False,
                )
                if mcp_match:
                    if mcp_match["id"] in processed_mcp_ids:
                        skipped += 1
                        continue
                    call = dict(call, call_name=mcp_match["name"], _mcp_id=mcp_match["id"])
                elif generic_fallback_due(call):
                    # Облако Krisp ещё не отдало встречу — создаём заметку с generic-именем,
                    # дальше retry-конвейер сам вставит транскрипт и переименует.
                    generic_fallback = True
                else:
                    skipped_auto += 1
                    continue
            else:
                skipped_auto += 1
                continue

        # Для не-generic имён тоже ищем MCP — берём MCP-имя и ID для дедупликации
        if not call.get("_mcp_id") and call["date"] is not None:
            if call["date_str"] not in mcp_cache:
                mcp_cache[call["date_str"]] = mcp_search_meetings(call["date_str"])
            mcp_match = best_match(
                call_start_for_matching(call),
                call["call_name"],
                mcp_cache[call["date_str"]],
                allow_name_fallback=not should_skip(call["call_name"]),
            )
            if mcp_match:
                if mcp_match["id"] in processed_mcp_ids:
                    skipped += 1
                    continue
                call = dict(call, call_name=mcp_match["name"], _mcp_id=mcp_match["id"])

        clean    = clean_name_for_filename(call["call_name"])
        filename = f"{{meeting}} {clean} – {call['date_str']}.md"
        with note_write_lock():
            note_index = build_note_index(VAULT_MEETINGS)
            filepath = find_existing_note_path(call, VAULT_MEETINGS / filename, note_index)

            # Если файл существует и транскрипт уже получен — пропускаем
            if filepath.exists():
                content = filepath.read_text(encoding="utf-8")
                if not note_is_pending(content):
                    if generic_fallback:
                        print(
                            f"ℹ «{call['call_name']}»: fallback-заметка не создана — "
                            f"найдена уже завершённая заметка {filepath.name}"
                        )
                    skipped += 1
                    continue
                if not should_retry_pending_note(filepath, content):
                    if generic_fallback:
                        print(
                            f"ℹ «{call['call_name']}»: fallback-заметка не создана — "
                            f"найдена pending-заметка старше {STALE_PENDING_RETRY_DAYS} дней: {filepath.name}"
                        )
                    skipped += 1
                    continue
                # Транскрипт ещё не получен — пробуем снова
                if generic_fallback:
                    print(
                        f"ℹ «{call['call_name']}»: fallback-заметка уже существует — "
                        f"повтор MCP для {filepath.name}"
                    )
                else:
                    print(f"↻ повтор MCP для: {filepath.name}")
            else:
                # 1. Создаём заметку сразу (с плейсхолдером транскрипта)
                filepath.write_text(build_note_text(call), encoding="utf-8")
                sync_note_timestamp(filepath, call["date_str"])
                if generic_fallback:
                    print(f"✓ fallback-заметка с generic-именем создана: {filepath.name}")
                else:
                    print(f"✓ создано: {filepath.name}")
                created += 1

        # Отмечаем MCP ID как обработанный (защита от дублей)
        if call.get("_mcp_id"):
            processed_mcp_ids.add(call["_mcp_id"])

        # 2. Тянем транскрипт из MCP
        success, filepath = fetch_and_inject_transcript(call, filepath)
        if not success:
            print(f"  ⚠ транскрипт не получен за отведённое время")

    print(
        f"\nГотово: создано {created}, уже существует {skipped}"
        + (f", пропущено авто-имён {skipped_auto}" if skipped_auto else "")
    )


def check_auth() -> int:
    """--check-auth: ensure-token + один лёгкий MCP-вызов, заметки не создаются."""
    if not get_access_token():
        print("✗ Krisp auth: токена нет или refresh не удался (см. строки выше)")
        return 1
    today = datetime.now().date().isoformat()
    result = mcp_call("search_meetings", {"query": today, "limit": 1})
    try:
        health = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))
    except Exception:
        health = {}
    status = health.get("status", "unknown")
    if _LAST_MCP_OK:
        extra = f" — {health.get('detail')}" if health.get("detail") else ""
        print(f"✓ Krisp auth: {status}{extra} (MCP ответил, ответ {'получен' if result else 'без data-строки'})")
        if status not in ("ok", "reauth_soon"):
            print(f"  ⚠ health-файл не обновился ({HEALTH_FILE})")
        return 0
    if status == "auth_error":
        print(f"✗ Krisp auth: auth_error — {health.get('detail') or '?'}")
    else:
        print(f"✗ Krisp auth: MCP не ответил (сеть/сервер?), последний статус в health: {status}")
    return 1


if __name__ == "__main__":
    if "--check-auth" in sys.argv[1:]:
        sys.exit(check_auth())
    main()
