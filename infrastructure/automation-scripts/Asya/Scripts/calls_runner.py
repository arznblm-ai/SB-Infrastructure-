#!/usr/bin/env python3
"""Ася: разбор каждого звонка в базы проектов (ADR-033).

Один тик таймера (asya-calls.timer, каждые 10 мин, oneshot):
  1. очередь вопросов о треке (`memory/calls-queue.json` в vault): ответ Антона
     (поле `track`, его пишет Ася в диалоге) -> перезапуск разбора с принудительным
     треком; нет ответа 24 ч -> «мимо», строка в следующий отчёт;
  2. кандидаты: `transcripts/{meeting} *.md` за 7 дней (или `--since`), mtime
     старше 20 мин, нет в state.json. Пустой/короткий транскрипт -> pending_retry
     до 24 ч, потом «нет транскрипта» в отчёт;
  3. Codex получает текст транскрипта и возвращает JSON без инструментов.
     Код сохраняет саммари в meetings/; предложения для баз и Todoist идут в черновик.
  4. код (не модель) шлёт `report_text` Антону токеном Аси, пишет строку в общий
     журнал Аси, `cost_usd` -> log.jsonl, state.json <- done.

Принцип как у Аси: детерминированное — код, суждение — модель. Сети у модели нет.

Запуск: python3 calls_runner.py [--dry-run] [--since YYYY-MM-DD] [--max N]
"""

import argparse
import fcntl
import glob
import json
import logging
import os
import re
import tempfile
from pathlib import Path
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import calls_text_engine
import asya_bot  # noqa: E402  (права, split_message, разбор CLI, атомарная запись)

logger = logging.getLogger("asya.calls")

MSK = ZoneInfo("Europe/Moscow")

# ---------------------------------------------------------------------------
# Константы и пути (vault-relative)
# ---------------------------------------------------------------------------
TRACKS = ("luch", "zekiro", "producer", "none")
TRACK_RU = {"luch": "Луч", "zekiro": "Зекиро", "producer": "фриланс", "none": "мимо"}
TRACK_ALIASES = {
    "luch": "luch", "луч": "luch", "луч ии": "luch",
    "zekiro": "zekiro", "зекиро": "zekiro",
    "producer": "producer", "фриланс": "producer", "портал": "producer", "portal": "producer",
    "none": "none", "мимо": "none", "личное": "none", "пропуск": "none",
}
CONFIDENCE_MIN = 0.7

TRANSCRIPTS_REL = "transcripts"
TRANSCRIPT_GLOB = "{meeting} *.md"
MEETINGS_REL = "meetings"
TRACK_MAP_REL = "context/{self} {plan} карта треков – 2026-08-19.md"
SUMMARIZER_REL = "system/skills/transcript-summarizer/SKILL.md"
KB_REL = {
    "luch": "tasks/Луч ИИ/{startup} {research} база знаний Луч ИИ – 2026-10-21.md",
    "zekiro": "tasks/Зекиро/{startup} {research} база знаний Зекиро – 2026-10-24.md",
    "producer": "tasks/Фриланс/{startup} {research} база знаний фриланс – 2026-10-24.md",
}
# Правила прав без пробелов (CLI режет списки по пробелам): глобы на файлы баз.
KB_WRITE_GLOBS_REL = (
    "tasks/Луч*/*база*знаний*",
    "tasks/Зекиро/*база*знаний*",
    "tasks/Фриланс/*база*знаний*",
)
QUEUE_REL = "infrastructure/Asya/memory/calls-queue.json"
JOURNAL_REL = "infrastructure/Asya/memory/{self} {research} общая память Аси с Антоном – 2026-10-20.md"

TODOIST_TOOLS = ("todoist_add_task", "todoist_set_track")
AVAILABLE_TOOLS = asya_bot.AVAILABLE_TOOLS  # Read,Glob,Grep,Edit,Write — без Bash/Web

EMPTY_MARKER = "Транскрипт не получен"
MIN_SPEAKER_LINES = 30
SETTLE_MINUTES = 20
WINDOW_DAYS = 7
RETRY_HOURS = 24
QUESTION_HOURS = 24
MAX_ATTEMPTS = 3  # первый прогон + retry ×2
BACKLOG_STANDALONE_HOURS = 6
CLAUDE_TIMEOUT = 1200

SPEAKER_RE = re.compile(r"^\*\*[^*\n]+\|\s*\d{1,2}:\d{2}(?::\d{2})?\*\*\s*$")
NAME_DATE_RE = re.compile(r"–\s*(\d{4}-\d{2}-\d{2})\.md$")
FM_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)

# Статусы state.json
ST_DONE = "done"
ST_RETRY = "pending_retry"  # транскрипта ещё нет
ST_ERROR = "error_retry"  # сбой claude, повтор следующим тиком
ST_TRACK = "pending_track"  # ждём ответа Антона о треке
ST_FAILED = "failed"
ST_NO_TRANSCRIPT = "no_transcript"
ST_UNPARSED = "done_unparsed"  # модель отработала (файлы могли быть записаны), но JSON не разобран — не повторять
ST_DUPLICATE = "duplicate"  # вторая запись уже разобранного разговора (Krisp + диктофон/быстрый путь)
FINAL = (ST_DONE, ST_FAILED, ST_NO_TRANSCRIPT, ST_UNPARSED, ST_DUPLICATE)
HANDLED = (ST_DONE, ST_TRACK, ST_UNPARSED)  # с такими сверяем новую запись на дубль

# Один разговор по двум записям: начало ±5 мин и длительность ±10%.
DUP_START_MINUTES = 5
DUP_DURATION_SHARE = 0.10
DATE_LINE_RE = re.compile(r"^\*\*Дата:\*\*\s*\d{4}-\d{2}-\d{2}\s+(\d{1,2}):(\d{2})", re.M)
TITLE_TIME_RE = re.compile(r"(?<!\d)(\d{1,2})[ :](\d{2})\s*([AP]M)\b", re.I)
STAMP_RE = re.compile(
    r"^(?:\*\*[^*\n]+\|\s*((?:\d{1,2}:)?\d{1,2}:\d{2})\*\*|\[((?:\d{1,2}:)?\d{1,2}:\d{2})\])", re.M
)
DURATION_LINE_RE = re.compile(r"^\*\*Длительность:\*\*\s*(?:(\d+)\s*ч)?\s*(?:(\d+)\s*мин)?", re.M)
RAW_DIRNAME = "raw"  # сырой вывод claude на каждый вызов: <home>/raw/<дата>-<slug>.txt


def _env_int(name, default):
    try:
        value = int(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


@dataclass
class Config:
    vault: str = field(default_factory=lambda: os.environ.get("ASYA_VAULT_DIR", "/root/second-brain"))
    home: str = field(default_factory=lambda: os.environ.get("ASYA_CALLS_HOME", "/var/lib/asya-calls"))
    home_dir: str = "/root"  # секреты сервера (.config, .claude, .hermes, .ssh)
    model: str = field(default_factory=lambda: os.environ.get("ASYA_CALLS_MODEL", "sonnet"))
    claude_bin: str = field(default_factory=lambda: os.environ.get("ASYA_CLAUDE_BIN", "/root/.local/bin/claude"))
    max_per_tick: int = field(default_factory=lambda: _env_int("ASYA_CALLS_MAX", 1))
    mcp_config: str = field(default_factory=lambda: os.environ.get("ASYA_CALLS_MCP_CONFIG", ""))
    prompt_file: str = field(default_factory=lambda: os.environ.get("ASYA_CALLS_PROMPT", ""))
    queue_file: str = field(default_factory=lambda: os.environ.get("ASYA_CALLS_QUEUE", ""))
    chatlog_dir: str = field(default_factory=lambda: os.environ.get("ASYA_CHATLOG_DIR", "/var/lib/asya/chatlog"))
    chat_id: str = field(
        default_factory=lambda: (os.environ.get("ASYA_ANTON_CHAT_ID") or os.environ.get("USER_ANTON_ID") or "").strip()
    )

    @property
    def workspace(self):
        return os.path.join(self.home, "workspace")

    @property
    def state_file(self):
        return os.path.join(self.home, "state.json")

    @property
    def log_file(self):
        return os.path.join(self.home, "log.jsonl")

    @property
    def raw_dir(self):
        return os.path.join(self.home, RAW_DIRNAME)

    @property
    def run_log(self):
        return os.path.join(self.home, "runner.log")

    def queue_path(self):
        return self.queue_file or os.path.join(self.vault, QUEUE_REL)

    def journal_path(self):
        return os.path.join(self.vault, JOURNAL_REL)

    def mcp_path(self):
        return self.mcp_config or os.path.join(self.workspace, "mcp.json")

    def prompt_path(self):
        if self.prompt_file:
            return self.prompt_file
        for cand in (os.path.join(HERE, "calls_prompt.md"), os.path.join(HERE, "..", "config", "calls_prompt.md")):
            if os.path.exists(cand):
                return cand
        return os.path.join(HERE, "calls_prompt.md")


def now_utc():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value):
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Права: один источник истины для CLI и calls-settings.json
# ---------------------------------------------------------------------------
def write_rules_paths(vault):
    """Абсолютные шаблоны, куда модели разрешены Edit/Write."""
    if " " in vault or "," in vault:
        raise ValueError("путь vault с пробелом/запятой ломает правила CLI: %r" % vault)
    base = asya_bot._abs_rule(vault)
    return ["%s/%s/**" % (base, MEETINGS_REL)] + ["%s/%s" % (base, g) for g in KB_WRITE_GLOBS_REL]


def allowed_tools(vault):
    """Edit/Write — только meetings/ (включая index.md) и три файла баз; Todoist — 2 тулзы.

    Голых Read/Glob/Grep нет (иначе чтение всего диска, см. ARCHITECTURE.md §3).
    """
    rules = []
    for path in write_rules_paths(vault):
        rules += ["Edit(%s)" % path, "Write(%s)" % path]
    return rules + ["mcp__todoist__" + t for t in TODOIST_TOOLS]


def deny_rules(vault, home_dir="/root"):
    """Как у Аси (приватные зоны, секреты, Bash/Web) + календарь целиком."""
    return asya_bot.deny_rules(vault, home_dir) + ["Read(%s/**)" % asya_bot._abs_rule(os.path.join(vault, "infrastructure/Kris/memory")), "mcp__gcal"]


def settings_payload(vault="/root/second-brain", home_dir="/root"):
    return {"permissions": {"allow": allowed_tools(vault), "deny": deny_rules(vault, home_dir)}}


def build_claude_cmd(prompt, cfg):
    return [
        cfg.claude_bin,
        "-p",
        prompt,
        "--model",
        cfg.model,
        "--output-format",
        "json",
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "project",
        "--no-session-persistence",
        "--tools",
        AVAILABLE_TOOLS,
        "--allowedTools",
        ",".join(allowed_tools(cfg.vault)),
        "--disallowedTools",
        ",".join(deny_rules(cfg.vault, cfg.home_dir)),
        "--mcp-config",
        cfg.mcp_path(),
        "--strict-mcp-config",
        "--add-dir",
        cfg.vault,
    ]


# ---------------------------------------------------------------------------
# Транскрипты
# ---------------------------------------------------------------------------
def frontmatter(text):
    m = FM_RE.match(text or "")
    if not m:
        return {}
    out = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith((" ", "-")):
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def transcript_date(path, text=None):
    m = NAME_DATE_RE.search(os.path.basename(path))
    raw = m.group(1) if m else frontmatter(text or "").get("date")
    try:
        return date.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return datetime.fromtimestamp(os.path.getmtime(path), tz=MSK).date()


def transcript_title(text, fallback=""):
    for line in (text or "").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def speaker_lines(text):
    """Реплики Krisp `**Имя | 00:33**`; формат без меток — непустые строки тела."""
    body = text or ""
    if "## Транскрипт" in body:
        body = body.split("## Транскрипт", 1)[1]
    count = sum(1 for ln in body.splitlines() if SPEAKER_RE.match(ln.strip()))
    if count:
        return count
    return sum(1 for ln in body.splitlines() if ln.strip() and not ln.startswith("#"))


def transcript_ready(text):
    """Готовность по числу реплик или по содержанию короткой облачной записи."""
    if EMPTY_MARKER in (text or ""):
        return False, "empty"
    n = speaker_lines(text)
    if n >= MIN_SPEAKER_LINES:
        return True, "ok:%d" % n
    fm = frontmatter(text)
    if fm.get("transcript_source") == "krisp-mcp" and fm.get("krisp_mcp_id"):
        body = (text or "").partition("## Транскрипт\n")[2].split("\n## ", 1)[0]
        stamps = [_clock_seconds(a) for a, _ in STAMP_RE.findall(body) if a]
        speech = STAMP_RE.sub("", body)
        duration = DURATION_LINE_RE.search(text)
        if duration and len(stamps) >= 2:
            minutes = int(duration[1] or 0) * 60 + int(duration[2] or 0)
            if (minutes > 0 and stamps == sorted(stamps) and stamps[-1] > stamps[0]
                    and stamps[-1] >= 0.8 * minutes * 60 and len(speech.split()) >= 100):
                return True, "cloud:%d" % n
    return False, "short:%d" % n


def _clock_seconds(stamp):
    total = 0
    for part in str(stamp).split(":"):
        total = total * 60 + int(part)
    return total


def call_signature(text):
    """(начало в минутах от полуночи MSK | None, длительность в секундах | None).

    Начало: время из названия Krisp («12:02 PM - … meeting») — у таких записей строка
    «Дата» бывает временем конца; иначе строка «Дата». Длительность: последняя метка
    времени в транскрипте (`**Имя | 19:41**` или `[00:19:41]`), запасной вариант —
    строка «Длительность» (она часто «0мин», поэтому вторая).
    """
    text = text or ""
    start = None
    m = TITLE_TIME_RE.search(transcript_title(text))
    if m:
        hour, minute = int(m.group(1)) % 12, int(m.group(2))
        if m.group(3).upper() == "PM":
            hour += 12
        start = hour * 60 + minute
    else:
        m = DATE_LINE_RE.search(text)
        if m:
            start = int(m.group(1)) * 60 + int(m.group(2))
    duration = None
    stamps = [a or b for a, b in STAMP_RE.findall(text)]
    if stamps:
        duration = max(_clock_seconds(x) for x in stamps)
    if not duration:
        m = DURATION_LINE_RE.search(text)
        if m and (m.group(1) or m.group(2)):
            duration = (int(m.group(1) or 0) * 60 + int(m.group(2) or 0)) * 60
    return start, (duration or None)


def same_call(sig_a, sig_b):
    """Две записи одного разговора. Нет начала или длительности у любой — не дубль."""
    (start_a, dur_a), (start_b, dur_b) = sig_a, sig_b
    if None in (start_a, dur_a, start_b, dur_b):
        return False
    if abs(start_a - start_b) > DUP_START_MINUTES:
        return False
    return abs(dur_a - dur_b) <= DUP_DURATION_SHARE * max(dur_a, dur_b)


def find_duplicate(cfg, state, cand):
    """Имя уже разобранного транскрипта того же разговора или None."""
    sig = call_signature(cand.get("text"))
    if None in sig:
        return None
    for name, entry in sorted(state.get("calls", {}).items()):
        if name == cand["name"] or entry.get("status") not in HANDLED:
            continue
        path = os.path.join(cfg.vault, TRANSCRIPTS_REL, name)
        m = NAME_DATE_RE.search(name)
        if not m or m.group(1) != cand["date"].isoformat():
            continue
        other = read_text(path)
        # A local placeholder can use the start time in the title, while the
        # cloud title has no time. Both exports retain the same capture date line.
        a, b = DATE_LINE_RE.search(cand["text"]), DATE_LINE_RE.search(other)
        if (cand.get("krisp_call_id") and cand["krisp_call_id"] == entry.get("krisp_call_id")
                and a and b and a[0] == b[0] and same_call((0, sig[1]), (0, call_signature(other)[1]))):
            return name
        if same_call(sig, call_signature(other)):
            return name
    return None


def snapshot_kb(cfg):
    """Содержимое трёх баз проектов до вызова модели: {путь: текст | None}."""
    out = {}
    for rel in KB_REL.values():
        path = os.path.join(cfg.vault, rel)
        out[path] = read_text(path) if os.path.exists(path) else None
    return out


def restore_kb(snapshot):
    """Вернуть базы к снимку. Список путей, которые модель успела изменить."""
    reverted = []
    for path, before in (snapshot or {}).items():
        if before is None:
            continue  # файла не было: созданное не удаляем
        if read_text(path) == before:
            continue
        tmp = path + ".tmp-calls"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(before)
        os.replace(tmp, path)
        reverted.append(path)
    return reverted


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def scan_candidates(cfg, state, now, since=None):
    """Файлы на разбор (старые первыми): окно дат, mtime ≥20 мин, не финальные в state."""
    start = since or (now.astimezone(MSK).date() - timedelta(days=WINDOW_DAYS))
    calls = state.get("calls", {})
    done_ids = {v.get("krisp_call_id") for v in calls.values() if v.get("status") in HANDLED and v.get("krisp_call_id")}
    out = []
    prefix = TRANSCRIPT_GLOB.split("*", 1)[0]  # "{meeting} " — фигурные скобки glob не любит
    for path in glob.glob(os.path.join(glob.escape(os.path.join(cfg.vault, TRANSCRIPTS_REL)), "*.md")):
        name = os.path.basename(path)
        if not name.startswith(prefix):
            continue
        entry = calls.get(name) or {}
        if entry.get("status") in FINAL or entry.get("status") == ST_TRACK:
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if now.timestamp() - mtime < SETTLE_MINUTES * 60:
            continue
        text = read_text(path)
        day = transcript_date(path, text)
        if day < start:
            continue
        call_id = frontmatter(text).get("krisp_call_id") or None
        if call_id and call_id in done_ids:
            continue  # тот же звонок уже разобран под другим именем файла
        out.append({"name": name, "path": path, "date": day, "krisp_call_id": call_id, "text": text})
    out.sort(key=lambda c: (c["date"], c["krisp_call_id"] or c["name"],
                            frontmatter(c["text"]).get("transcript_source") != "krisp-mcp", c["name"]))
    return out


# ---------------------------------------------------------------------------
# Разбор ответа модели
# ---------------------------------------------------------------------------
def normalize_track(value):
    key = " ".join(str(value or "").strip().lower().split())
    return TRACK_ALIASES.get(key)


def _top_level_objects(text):
    """JSON-объекты верхнего уровня в тексте по порядку (вложенные не отдельно)."""
    decoder = json.JSONDecoder()
    out, idx = [], text.find("{")
    while idx != -1:
        try:
            obj, end = decoder.raw_decode(text, idx)
        except ValueError:
            idx = text.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            out.append(obj)
        idx = text.find("{", end)
    return out


def extract_result_json(text, _depth=0):
    """Последний JSON-объект ВЕРХНЕГО уровня с ключом track (фенсы и текст вокруг не мешают).

    Вложенные объекты с track (элементы tasks) не берутся — 24.10 на этом падал разбор
    звонка 17.10. Обёртка `claude -p --output-format json` ({"result": "..."}) разворачивается.
    Объект с report_text предпочтительнее голого {"track": ...}.
    """
    if not text or _depth > 2:
        return None
    objs = _top_level_objects(str(text))
    with_track = [o for o in objs if "track" in o]
    full = [o for o in with_track if "report_text" in o]
    if full or with_track:
        return (full or with_track)[-1]
    for o in reversed(objs):  # обёртка CLI
        if isinstance(o.get("result"), str):
            inner = extract_result_json(o["result"], _depth + 1)
            if inner is not None:
                return inner
    return None


def validate_result(obj):
    """Нормализованный результат или None, если схема не соблюдена."""
    if not isinstance(obj, dict):
        return None
    track = normalize_track(obj.get("track"))
    try:
        confidence = float(obj.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    report = str(obj.get("report_text") or "").strip()
    return {
        "track": track,
        "confidence": max(0.0, min(1.0, confidence)),
        "secondary_tracks": [t for t in (normalize_track(x) for x in obj.get("secondary_tracks") or []) if t],
        "summary_path": str(obj.get("summary_path") or "").strip(),
        "kb_updates": obj.get("kb_updates") if isinstance(obj.get("kb_updates"), list) else [],
        "tasks": obj.get("tasks") if isinstance(obj.get("tasks"), list) else [],
        "report_text": report,
    }


def claude_cost(stdout):
    try:
        return json.loads(stdout).get("total_cost_usd")
    except (ValueError, AttributeError, TypeError):
        return None


def _slug(name):
    base = re.sub(r"\.md$", "", os.path.basename(name or "call"))
    base = re.sub(r"^\{meeting\}\s*", "", base)
    base = re.sub(r"[^\w]+", "-", base, flags=re.U).strip("-").lower()
    return base[:80] or "call"


def save_raw(cfg, name, raw, now):
    """Сырой вывод модели на диск (для разбора bad_json). Путь или None."""
    try:
        os.makedirs(cfg.raw_dir, exist_ok=True)
        stamp = now.astimezone(MSK).strftime("%Y-%m-%d-%H%M%S")
        path = os.path.join(cfg.raw_dir, "%s-%s.txt" % (stamp, _slug(name)))
        with open(path, "w", encoding="utf-8") as f:
            f.write(raw or "")
        return path
    except OSError as exc:
        logger.warning("raw не сохранён: %s", exc)
        return None


def codex_draft(cfg, cand, forced_track=None):
    """Only the approved transcript and bounded project descriptors reach Codex."""
    context = {
        "luch": "Луч ИИ: работа агентства, его команда и клиентские проекты",
        "zekiro": "Зекиро: стартап, разработка и продажа агентов для бизнеса",
        "producer": "Портал и собственные проекты Антона как креативного продюсера",
        "instruction": "Название клиента само по себе не определяет трек. Укажи конкретные "
                       "решения и владельцев только если они подтверждены транскриптом. "
                       "Уточни, что неизвестно. Обновления баз и задачи — предложения.",
    }
    with tempfile.TemporaryDirectory(prefix="asya-calls-codex-") as workspace:
        return calls_text_engine.analyze(cand["text"], cand["date"], context, workspace,
                                         forced_track=forced_track)


def load_named_candidate(cfg, name):
    if Path(name).name != name or not name.startswith("{meeting} ") or not NAME_DATE_RE.search(name):
        raise ValueError("invalid transcript filename")
    root = (Path(cfg.vault) / TRANSCRIPTS_REL).resolve()
    path = root / name
    if path.resolve().parent != root:
        raise ValueError("transcript outside approved directory")
    text = path.read_text(encoding="utf-8")
    ready, why = transcript_ready(text)
    if not ready:
        raise ValueError("transcript not ready: " + why)
    return {"name": name, "path": str(path), "date": transcript_date(str(path), text),
            "krisp_call_id": frontmatter(text).get("krisp_call_id"), "text": text}


def write_codex_summary(cfg, cand, draft, existing_summary=None):
    """The file name and frontmatter are chosen by code. Never replace another call."""
    root = Path(cfg.vault) / MEETINGS_REL
    root.mkdir(exist_ok=True)
    name = "{meeting} {summary} " + cand["name"].removeprefix("{meeting} ")
    if existing_summary:
        known = Path(existing_summary)
        if known.parts[:-1] not in ((MEETINGS_REL,), ()):
            raise ValueError("invalid existing summary")
        name = known.name
    target = root / name
    rel = str(target.relative_to(cfg.vault))
    if target.resolve().parent != root.resolve():
        raise ValueError("summary outside meetings")
    source = f'{TRANSCRIPTS_REL}/{cand["name"]}'
    marker = "source: " + json.dumps(source, ensure_ascii=False)
    prior = target.read_text(encoding="utf-8") if target.exists() else ""
    if prior and marker not in prior.splitlines() and not existing_summary:
        raise ValueError("existing summary belongs to a different workflow")
    track = draft["track"] if draft["confidence"] >= CONFIDENCE_MIN else "none"
    body = draft["summary_markdown"].strip()
    body = re.sub(r"^---\s*\n.*?^---\s*\n", "", body, count=1, flags=re.M | re.S) if body.startswith("---\n") else body
    links = ["- Транскрипт: [[" + cand["name"].removesuffix(".md") + "]]"]
    if track in KB_REL:
        links.append("- База проекта: [[" + Path(KB_REL[track]).stem + "]]")
    call_id = cand.get("krisp_call_id")
    call_marker = "krisp_call_id: " + json.dumps(call_id, ensure_ascii=False) + "\n" if call_id else ""
    content = (f"---\ntrack: {track}\ndate: {cand['date']}\n{marker}\n{call_marker}---\n\n"
               f"{body}\n\n## Связи\n" + "\n".join(links) + "\n")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=root, delete=False) as temp:
        temp.write(content)
    try:
        os.chmod(temp.name, 0o644)
        if prior:
            os.replace(temp.name, target)
        else:
            os.link(temp.name, target)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return rel


# ---------------------------------------------------------------------------
# Промпт
# ---------------------------------------------------------------------------
def build_prompt(cfg, cand, forced_track=None, existing_summary=None, now=None):
    try:
        with open(cfg.prompt_path(), "r", encoding="utf-8") as f:
            instructions = f.read().strip()
    except OSError:
        raise RuntimeError("нет файла задания %s" % cfg.prompt_path())
    v = lambda rel: os.path.join(cfg.vault, rel)  # noqa: E731
    local = (now or now_utc()).astimezone(MSK)
    lines = [
        instructions,
        "",
        "## Этот звонок",
        "",
        "- Сейчас: %s MSK." % local.strftime("%Y-%m-%d %H:%M"),
        "- Транскрипт: %s" % cand["path"],
        "- Дата звонка: %s" % cand["date"].isoformat(),
        "- krisp_call_id: %s" % (cand.get("krisp_call_id") or "—"),
        "- Карта треков: %s" % v(TRACK_MAP_REL),
        "- Формат саммари: %s" % v(SUMMARIZER_REL),
        "- Папка саммари: %s/" % v(MEETINGS_REL),
        "- Индекс встреч: %s" % v(os.path.join(MEETINGS_REL, "index.md")),
        "- База Луч (luch): %s" % v(KB_REL["luch"]),
        "- База Зекиро (zekiro): %s" % v(KB_REL["zekiro"]),
        "- База фриланс (producer): %s" % v(KB_REL["producer"]),
    ]
    if forced_track:
        lines.append(
            "- ТРЕК ЗАДАН АНТОНОМ: %s (%s). Не определяй заново, confidence = 1.0."
            % (forced_track, TRACK_RU.get(forced_track, forced_track))
        )
        if existing_summary:
            lines.append(
                "- Саммари уже создано прошлым разбором с track: none: %s — обнови его (Edit: track и «Связи»), второе не создавай."
                % existing_summary
            )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# State, очередь, журнал, лог
# ---------------------------------------------------------------------------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def load_state(cfg):
    state = load_json(cfg.state_file, {})
    state.setdefault("calls", {})
    state.setdefault("backlog", [])
    return state


def load_queue(cfg):
    queue = load_json(cfg.queue_path(), {})
    if not isinstance(queue.get("pending"), list):
        queue["pending"] = []
    return queue


def merge_queue(ours, disk):
    """Наша очередь + ответы, которые Ася записала на диск за время тика."""
    on_disk = {q.get("transcript"): q for q in disk.get("pending", []) if isinstance(q, dict)}
    merged = dict(ours)
    items = []
    for item in ours.get("pending", []):
        theirs = on_disk.pop(item.get("transcript"), None)
        if theirs and item.get("status") in (None, "pending") and not item.get("track") and theirs.get("track"):
            item = dict(item, track=theirs["track"])
        items.append(item)
    items += [q for q in on_disk.values()]  # чужие записи не теряем
    merged["pending"] = items
    return merged


def append_log(cfg, record):
    os.makedirs(os.path.dirname(cfg.log_file), exist_ok=True)
    with open(cfg.log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def journal_insert(text, line):
    """Вставить строку сразу под `## Журнал` (над старыми `- ` строками)."""
    lines = text.splitlines()
    try:
        head = next(i for i, ln in enumerate(lines) if ln.strip() == "## Журнал")
    except StopIteration:
        return text.rstrip("\n") + "\n\n## Журнал\n\n" + line + "\n"
    pos = None
    for i in range(head + 1, len(lines)):
        if lines[i].startswith("## "):
            pos = i
            while pos > head + 1 and not lines[pos - 1].strip():
                pos -= 1
            break
        if lines[i].startswith("- "):
            pos = i
            break
    if pos is None:
        pos = len(lines)
        while pos > head + 1 and not lines[pos - 1].strip():
            pos -= 1
    lines.insert(pos, line)
    return "\n".join(lines) + "\n"


def append_journal(cfg, what, now):
    path = cfg.journal_path()
    if not os.path.exists(path):
        logger.warning("нет общего журнала %s — строку не пишу", path)
        return False
    stamp = now.astimezone(MSK).strftime("%Y-%m-%d %H:%M")
    line = "- %s · tg · %s" % (stamp, " ".join(str(what).split()))
    tmp = path + ".tmp-calls"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(journal_insert(read_text(path), line))
    os.replace(tmp, path)
    return True


def chatlog_note(cfg, text, now):
    """Вопрос/отчёт — в чатлог дня Аси, чтобы диалоговая Ася видела, о чём спросили."""
    try:
        line = asya_bot.format_chatlog_line("Ася [разбор звонков]", text, dt=now)
        asya_bot.append_chatlog([line], dt=now, chatlog_dir=cfg.chatlog_dir)
    except OSError as exc:
        logger.warning("чатлог Аси не записан: %s", exc)


# ---------------------------------------------------------------------------
# Telegram (токен из env, не печатается)
# ---------------------------------------------------------------------------
def send_telegram(cfg, text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not cfg.chat_id:
        logger.warning("нет TELEGRAM_BOT_TOKEN или chat id — отчёт не отправлен")
        return False
    import httpx  # лениво: тестам и dry-run не нужен

    ok = True
    for chunk in asya_bot.split_message(text):
        try:
            resp = httpx.post(
                "https://api.telegram.org/bot%s/sendMessage" % token,
                json={"chat_id": cfg.chat_id, "text": chunk, "disable_web_page_preview": True},
                timeout=30,
            )
            ok = ok and resp.status_code == 200
            if resp.status_code != 200:
                logger.warning("Telegram ответил %s", resp.status_code)
        except Exception as exc:  # noqa: BLE001 - в тексте исключения может быть URL с токеном
            logger.warning("Telegram: сбой отправки (%s)", type(exc).__name__)
            ok = False
    return ok


# ---------------------------------------------------------------------------
# Тик
# ---------------------------------------------------------------------------
QUESTION_TAIL = "К какому проекту звонок? Ответь мне одним словом: Луч / Зекиро / фриланс / мимо."


def _short(name):
    return re.sub(r"\.md$", "", name)


class Tick:
    """Один прогон. claude_fn(prompt, cfg) -> (text, kind, cost); send_fn(cfg, text) -> bool."""

    def __init__(self, cfg, now=None, dry_run=False, since=None, max_calls=None, claude_fn=None, send_fn=None):
        self.cfg = cfg
        self.now = now or now_utc()
        self.dry = dry_run
        self.since = since
        self.max = max_calls if max_calls is not None else cfg.max_per_tick
        self.claude_fn = claude_fn
        self.send_fn = send_fn or send_telegram
        self.state = load_state(cfg)
        self.queue = load_queue(cfg)
        self.queue_dirty = False
        self.used = 0
        self.actions = []  # для dry-run и отчёта о тике

    # --- вывод ---------------------------------------------------------------
    def plan(self, msg):
        self.actions.append(msg)
        if self.dry:
            print(msg)

    def entry(self, name):
        return self.state["calls"].setdefault(name, {})

    def backlog(self, line):
        self.state["backlog"].append({"at": _iso(self.now), "text": line})

    def take_backlog(self):
        lines = [b["text"] for b in self.state["backlog"]]
        self.state["backlog"] = []
        return lines

    def send(self, text, with_backlog=True):
        extra = self.take_backlog() if with_backlog else []
        if extra:
            text = text.rstrip() + "\n\nТакже:\n" + "\n".join("- " + x for x in extra)
        ok = self.send_fn(self.cfg, text)
        chatlog_note(self.cfg, text, self.now)
        return ok

    # --- шаги ---------------------------------------------------------------
    def run(self):
        self.process_queue()
        self.process_candidates()
        self.flush_old_backlog()
        if not self.dry:
            asya_bot.write_json_atomic(self.cfg.state_file, self.state)
            if self.queue_dirty:
                # Ася могла вписать ответ Антона, пока шёл тик: перечитать и не затереть
                merged = merge_queue(self.queue, load_queue(self.cfg))
                asya_bot.write_json_atomic(self.cfg.queue_path(), merged)
        return self.actions

    def process_queue(self):
        for item in self.queue["pending"]:
            if item.get("status") not in (None, "pending"):
                continue
            name = item.get("transcript") or item.get("id")
            track = normalize_track(item.get("track")) if item.get("track") else None
            asked = _parse_iso(item.get("asked_at")) or self.now
            if track == "none":
                self.plan("очередь: %s -> мимо (ответ Антона)" % name)
                if not self.dry:
                    item.update(status="resolved", resolved_at=_iso(self.now), track="none")
                    self.queue_dirty = True
                    self.entry(name).update(status=ST_DONE, track="none", updated_at=_iso(self.now))
                    append_journal(self.cfg, "📞 звонок «%s»: мимо (ответ Антона)" % _short(name), self.now)
            elif track:
                if self.used >= self.max:
                    self.plan("очередь: %s -> %s, перезапуск в следующем тике (лимит)" % (name, track))
                    continue
                path = os.path.join(self.cfg.vault, TRANSCRIPTS_REL, name)
                text = read_text(path)
                if not text:
                    self.plan("очередь: %s — транскрипт пропал, закрываю" % name)
                    if not self.dry:
                        item.update(status="resolved", resolved_at=_iso(self.now))
                        self.queue_dirty = True
                        self.entry(name).update(status=ST_FAILED, updated_at=_iso(self.now))
                    continue
                cand = {
                    "name": name, "path": path, "date": transcript_date(path, text),
                    "krisp_call_id": frontmatter(text).get("krisp_call_id"), "text": text,
                }
                self.plan("очередь: %s -> перезапуск разбора с треком %s" % (name, track))
                if not self.dry:
                    resolved = self.analyze(cand, forced_track=track, existing_summary=item.get("summary_path"))
                    if resolved:
                        item.update(status="resolved", resolved_at=_iso(self.now))
                        self.queue_dirty = True
            elif self.now - asked >= timedelta(hours=QUESTION_HOURS):
                self.plan("очередь: %s — нет ответа 24 ч -> мимо" % name)
                if not self.dry:
                    item.update(status="expired", resolved_at=_iso(self.now), track="none")
                    self.queue_dirty = True
                    self.entry(name).update(status=ST_DONE, track="none", updated_at=_iso(self.now))
                    self.backlog("«%s»: ответа о проекте не было 24 ч, считаю мимо" % _short(name))

    def process_candidates(self):
        queued = {q.get("transcript") for q in self.queue["pending"] if q.get("status") in (None, "pending")}
        for cand in scan_candidates(self.cfg, self.state, self.now, self.since):
            name = cand["name"]
            if name in queued:
                continue  # ждёт ответа о треке — разбирается только из очереди
            ready, why = transcript_ready(cand["text"])
            entry = self.state["calls"].get(name) or {}
            if not ready:
                first = _parse_iso(entry.get("first_seen")) or self.now
                if self.now - first >= timedelta(hours=RETRY_HOURS):
                    self.plan("%s: нет транскрипта 24 ч (%s) -> в отчёт" % (name, why))
                    if not self.dry:
                        self.entry(name).update(status=ST_NO_TRANSCRIPT, updated_at=_iso(self.now))
                        self.backlog("«%s»: не разобран, нет транскрипта" % _short(name))
                else:
                    self.plan("%s: транскрипт не готов (%s), жду" % (name, why))
                    if not self.dry:
                        e = self.entry(name)
                        e.setdefault("first_seen", _iso(self.now))
                        e.update(status=ST_RETRY, krisp_call_id=cand["krisp_call_id"], updated_at=_iso(self.now))
                continue
            twin = find_duplicate(self.cfg, self.state, cand)
            if twin:
                # тот же разговор по второй записи: модель не зовём, Антону не пишем
                self.plan("%s: дубль разговора «%s» -> пропуск" % (name, _short(twin)))
                if not self.dry:
                    self.entry(name).update(status=ST_DUPLICATE, duplicate_of=twin,
                                            krisp_call_id=cand["krisp_call_id"], updated_at=_iso(self.now))
                continue
            if self.used >= self.max:
                self.plan("%s: в очереди на разбор (лимит %d за тик)" % (name, self.max))
                continue
            self.plan("%s: разбор (%s, %s)" % (name, cand["date"].isoformat(), why))
            if not self.dry:
                self.analyze(cand)
            else:
                self.used += 1

    def analyze(self, cand, forced_track=None, existing_summary=None):
        """Один вызов модели. True — звонок закрыт (done/вопрос задан/failed)."""
        self.used += 1
        name = cand["name"]
        entry = self.entry(name)
        entry.setdefault("first_seen", _iso(self.now))
        entry["krisp_call_id"] = cand.get("krisp_call_id")
        attempt = int(entry.get("attempts") or 0) + 1
        entry["attempts"] = attempt
        started = time.monotonic()
        kb_before = {}
        if self.claude_fn is not None:  # test injection for the runner state machine
            prompt = build_prompt(self.cfg, cand, forced_track, existing_summary, self.now)
            kb_before = snapshot_kb(self.cfg)
            res = self.claude_fn(prompt, self.cfg)
            text, kind, cost = res[:3]
            raw = res[3] if len(res) > 3 else text
        else:
            cost = None
            try:
                draft = codex_draft(self.cfg, cand, forced_track)
                summary = write_codex_summary(self.cfg, cand, draft, existing_summary)
            except (ValueError, RuntimeError, OSError) as exc:
                logger.warning("engine=codex call=%s error=%s", name, type(exc).__name__)
                text, raw, kind = "", type(exc).__name__, "codex_error"
            else:
                raw = json.dumps(draft, ensure_ascii=False, indent=2)
                result = {**draft, "summary_path": summary, "kb_updates": [], "tasks": []}
                result["report_text"] += "\nСаммари сохранено. Базы и Todoist не изменялись."
                if draft["kb_updates"] or draft["tasks"]:
                    result["report_text"] += "\nПредложения к проверке: базы %d, задачи %d." % (
                        len(draft["kb_updates"]), len(draft["tasks"]))
                text, kind = json.dumps(result, ensure_ascii=False), None
        raw_path = save_raw(self.cfg, name, raw, self.now)
        result = None
        if not kind:
            result = validate_result(extract_result_json(text))
            if not result or not result["report_text"] or (forced_track is None and result["track"] is None):
                result = None
        log = {
            "ts": _iso(self.now), "transcript": name, "attempt": attempt, "model": (self.cfg.model if self.claude_fn else os.environ.get("ASYA_CALLS_CODEX_MODEL", "codex-default")),
            "forced_track": forced_track, "error": kind if kind else (None if result else "bad_json"),
            "cost_usd": cost, "duration_s": round(time.monotonic() - started, 1), "raw": raw_path,
        }
        if not kind and result is None:
            # Модель отработала: саммари и базы могли быть уже записаны. Повтор = риск дублей.
            append_log(self.cfg, log)
            entry.update(status=ST_UNPARSED, error="bad_json", raw=raw_path, updated_at=_iso(self.now))
            self.send(
                "Разобрала звонок «%s», но не смогла собрать отчет. Проверь саммари в meetings/ и базу проекта.\n"
                "Сырой ответ: %s" % (_short(name), raw_path or "не сохранен")
            )
            append_journal(self.cfg, "📞 звонок «%s»: разобран, отчет не собран (raw на VPS)" % _short(name), self.now)
            return True
        if kind:
            append_log(self.cfg, log)
            if attempt >= MAX_ATTEMPTS:
                entry.update(status=ST_FAILED, error=kind, updated_at=_iso(self.now))
                self.send("Не смогла разобрать звонок «%s» (%s, попыток %d). Посмотри руками." % (_short(name), kind, attempt))
                return True
            entry.update(status=ST_ERROR, error=kind, updated_at=_iso(self.now))
            return False

        track = forced_track or result["track"]
        # Трек «мимо» или уверенность ниже порога: в базы проектов и в задачи ничего не идёт.
        # Базы проверяет код: правки модели откатываются к снимку до вызова.
        guard_note = ""
        if forced_track is None and (track in (None, "none") or result["confidence"] < CONFIDENCE_MIN):
            reverted = restore_kb(kb_before)
            if reverted:
                logger.warning("%s: трек не ясен, откатила правки баз: %s", name,
                               ", ".join(os.path.basename(p) for p in reverted))
                log["kb_reverted"] = len(reverted)
            result["kb_updates"] = []
            if result["tasks"]:
                titles = "; ".join(str((t or {}).get("title") or "?") for t in result["tasks"] if isinstance(t, dict))
                guard_note = "\n\nПроект не ясен, а задачи в «Мои» уже поставлены: %s. Проверь, лишние закрой." % (titles or "?")
                log["tasks_without_track"] = len(result["tasks"])
        log.update(track=track, confidence=result["confidence"], summary_path=result["summary_path"],
                   kb_updates=len(result["kb_updates"]), tasks=len(result["tasks"]))
        append_log(self.cfg, log)
        entry.pop("error", None)

        if forced_track is None and (result["confidence"] < CONFIDENCE_MIN or track is None):
            entry.update(status=ST_TRACK, track=None, summary_path=result["summary_path"], attempts=0,
                         updated_at=_iso(self.now))
            self.queue["pending"] = [q for q in self.queue["pending"] if q.get("transcript") != name]
            self.queue["pending"].append({
                "id": name, "transcript": name, "title": transcript_title(cand["text"], _short(name)),
                "date": cand["date"].isoformat(), "summary_path": result["summary_path"],
                "guess": result["track"], "confidence": result["confidence"],
                "asked_at": _iso(self.now), "status": "pending", "track": None,
            })
            self.queue_dirty = True
            self.send(result["report_text"].rstrip() + guard_note + "\n\n" + QUESTION_TAIL, with_backlog=False)
            append_journal(self.cfg, "📞 звонок «%s»: не уверена в проекте, спросила Антона" % _short(name), self.now)
            return True

        entry.update(status=ST_DONE, track=track, summary_path=result["summary_path"], updated_at=_iso(self.now))
        self.send(result["report_text"].rstrip() + guard_note)
        summary = os.path.basename(result["summary_path"]).replace(".md", "") if result["summary_path"] else ""
        what = "📞 разбор звонка «%s»: %s" % (_short(name), TRACK_RU.get(track, track))
        if summary:
            what += ", саммари [[%s]]" % summary
        if result["kb_updates"]:
            what += ", в базу %d" % len(result["kb_updates"])
        if result["tasks"]:
            what += ", задач %d" % len(result["tasks"])
        append_journal(self.cfg, what, self.now)
        return True

    def flush_old_backlog(self):
        """Строки «мимо»/«нет транскрипта» ждут отчёта, но не дольше 6 ч."""
        items = self.state["backlog"]
        if not items:
            return
        oldest = min((_parse_iso(b.get("at")) or self.now) for b in items)
        if self.now - oldest < timedelta(hours=BACKLOG_STANDALONE_HOURS):
            return
        self.plan("отдельное сообщение: %d строк без отчёта" % len(items))
        if not self.dry:
            lines = self.take_backlog()
            self.send("Разбор звонков:\n" + "\n".join("- " + x for x in lines), with_backlog=False)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def setup_logging(cfg):  # pragma: no cover - побочный эффект
    os.makedirs(cfg.home, exist_ok=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # в URL лежит токен
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(cfg.run_log), logging.StreamHandler(sys.stdout)],
    )


def main(argv=None):  # pragma: no cover - рантайм
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="только показать кандидатов и план, без модели/записей/отправок")
    ap.add_argument("--since", help="бэкфилл: брать транскрипты с даты YYYY-MM-DD (вместо 7 дней)")
    ap.add_argument("--max", type=int, help="сколько звонков разбирать за тик (дефолт ASYA_CALLS_MAX или 1)")
    ap.add_argument("--preview-call", help="разобрать один транскрипт в stdout, без записи")
    ap.add_argument("--retry-call", help="повторить один failed транскрипт без Telegram")
    args = ap.parse_args(argv)
    cfg = Config()
    if args.preview_call:
        print(json.dumps(codex_draft(cfg, load_named_candidate(cfg, args.preview_call)), ensure_ascii=False))
        return 0
    since_raw = args.since or os.environ.get("ASYA_CALLS_SINCE", "").strip()  # бэкфилл и через drop-in юнита
    since = date.fromisoformat(since_raw) if since_raw else None
    if args.dry_run:
        logging.basicConfig(level=logging.WARNING)
        print("dry-run: vault=%s, модель=%s, лимит за тик=%s" % (cfg.vault, cfg.model, args.max or cfg.max_per_tick))
        actions = Tick(cfg, dry_run=True, since=since, max_calls=args.max).run()
        if not actions:
            print("кандидатов нет")
        return 0
    setup_logging(cfg)
    os.makedirs(cfg.home, exist_ok=True)
    with open(os.path.join(cfg.home, ".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.info("другой тик ещё идёт — выхожу")
            return 0
        if args.retry_call:
            tick = Tick(cfg, send_fn=lambda *_: True)
            cand = load_named_candidate(cfg, args.retry_call)
            entry = tick.state["calls"].get(cand["name"], {})
            if entry.get("status") != ST_FAILED:
                ap.error("--retry-call requires a failed call")
            if find_duplicate(cfg, tick.state, cand):
                ap.error("matching call already analyzed")
            entry["attempts"] = 0
            tick.send = lambda *_a, **_k: True
            tick.analyze(cand)
            asya_bot.write_json_atomic(cfg.state_file, tick.state)
            if tick.queue_dirty:
                asya_bot.write_json_atomic(cfg.queue_path(), merge_queue(tick.queue, load_queue(cfg)))
            print(json.dumps({k: entry.get(k) for k in ("status", "track", "summary_path", "error")}, ensure_ascii=False))
            return 0 if entry.get("status") in (ST_DONE, ST_TRACK) else 1
        actions = Tick(cfg, since=since, max_calls=args.max).run()
    logger.info("тик: %d действий", len(actions))
    for a in actions:
        logger.info("  %s", a)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
