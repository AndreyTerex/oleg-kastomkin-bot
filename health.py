"""Сводка здоровья Олега за сутки: сколько ответил, какими моделями, где отказывал и сколько лежала связь.

Счётчики пополняются точечными вызовами из кода (llm, chat, bot, utils) и выборкой состояния раз в 30 секунд
(cogs/health.py). Всё — в памяти, словарями: на скорость ответов это не влияет. Раз в минуту снимок уходит
в data/health.json (в отдельном потоке), поэтому перезапуск бота сутки не обнуляет.

Ни один вызов отсюда не бросает исключений: сломанная статистика не должна ломать бота.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("scrimbot.health")

HEALTH_FILE = "health.json"
WINDOW = 24 * 3600
BUCKET = 3600
# Сбой дольше этого — серьёзный: одно уведомление админу.
SERIOUS_AFTER = 600
# Перерыв в работе бота короче этого — обычный перезапуск, не простой.
DOWNTIME_MIN = 120
# Отказы нейросетей без единого ответа: не меньше стольких подряд — уже сбой, а не случайность.
LLM_FAIL_STREAK = 2
# Нейросетей никто не спрашивал столько после последнего отказа — сбой считаем закончившимся на нём.
LLM_IDLE_CLOSE = 900
MAX_EVENTS = 100

OUTAGE_KINDS = ("llm", "database", "discord", "vpn", "bot")
OUTAGE_NAMES = {
    "llm": "Нейросети",
    "database": "Общая база",
    "discord": "Discord",
    "vpn": "VPN",
    "bot": "Этот экземпляр не работал",
}
EXPIRED_NAMES = {"button": "кнопки", "command": "команды", "response": "ответы"}
FAILURE_NAMES = {"timeout": "не уложились по времени", "limit": "все на лимите", "other": "сеть или ошибки"}


def failure_kind(message: str) -> str:
    """Причина отказа нейросетей по тексту LLMUnavailable."""
    text = message.lower()
    if "время" in text or "timeout" in text:
        return "timeout"
    if "лимит" in text:
        return "limit"
    return "other"


@dataclass
class OutageStats:
    count: int = 0
    total: float = 0.0
    longest: float = 0.0
    ongoing_since: float | None = None


@dataclass
class Summary:
    replies: Counter = field(default_factory=Counter)
    failures: Counter = field(default_factory=Counter)
    chat_failures: int = 0
    expired: Counter = field(default_factory=Counter)
    starts: int = 0
    outages: dict[str, OutageStats] = field(default_factory=dict)
    limits: list[tuple[float, str, float]] = field(default_factory=list)
    serious: list[tuple[str, float]] = field(default_factory=list)

    @property
    def reply_total(self) -> int:
        return sum(self.replies.values())

    @property
    def failure_total(self) -> int:
        return sum(self.failures.values())

    def troubled(self) -> bool:
        return bool(self.failure_total or self.chat_failures or sum(self.expired.values()) or self.limits
                    or any(stats.count for stats in self.outages.values()))


class HealthLog:
    def __init__(self, path: str | os.PathLike[str] | None = None, clock=time.time) -> None:
        self.path = Path(path) if path is not None else None
        self.clock = clock
        self.buckets: dict[int, Counter] = {}
        self.events: list[list] = []  # [время, вид, текст, до]
        self.outages: dict[str, list[list]] = {kind: [] for kind in OUTAGE_KINDS}  # [начало, конец|None]
        self.llm_fail_since: float | None = None
        self.llm_last_fail: float | None = None
        self.llm_streak = 0
        self.meta: dict = {}
        self.last_seen: float | None = None
        self.limited: set[str] = set()
        self.all_blocked = False
        self.dirty = False

    # --- запись ---------------------------------------------------------------

    def count(self, key: str, amount: int = 1, at: float | None = None) -> None:
        try:
            now = self.clock() if at is None else at
            hour = int(now // BUCKET * BUCKET)
            bucket = self.buckets.get(hour)
            if bucket is None:
                bucket = self.buckets[hour] = Counter()
            bucket[key] += amount
            self.dirty = True
        except Exception:
            pass

    def llm_reply(self, model: str) -> None:
        """Нейросеть ответила (любая функция Олега: чат, прожарка, мемы, викторина)."""
        try:
            now = self.clock()
            self.count(f"reply:{model}", at=now)
            self.llm_streak = 0
            self.llm_fail_since = None
            self._close("llm", now)
        except Exception:
            pass

    def llm_failure(self, reason: str) -> None:
        """Ни одна нейросеть не ответила на запрос."""
        try:
            now = self.clock()
            self.count(f"fail:{failure_kind(reason)}", at=now)
            if self.llm_streak == 0:
                self.llm_fail_since = now
            self.llm_streak += 1
            self.llm_last_fail = now
            if self.llm_streak >= LLM_FAIL_STREAK:
                self._open("llm", self.llm_fail_since or now)
        except Exception:
            pass

    def event(self, kind: str, text: str, until: float = 0.0) -> None:
        try:
            self.events.append([self.clock(), kind, text, until])
            del self.events[:-MAX_EVENTS]
            self.dirty = True
        except Exception:
            pass

    def set_state(self, kind: str, broken: bool, since: float | None = None) -> None:
        """Состояние связи сейчас: сломано (с since, если известно) или в порядке."""
        try:
            now = self.clock()
            if broken:
                self._open(kind, min(since, now) if since else now)
            else:
                self._close(kind, now)
        except Exception:
            pass

    def sample_llm(self, all_blocked: bool, limited: dict[str, float]) -> None:
        """Выборка состояния нейросетей: все на лимите? какие модели упёрлись в суточный лимит (label → до)."""
        try:
            now = self.clock()
            for label, until in limited.items():
                if label not in self.limited:
                    self.event("limit", label, until)
            self.limited = set(limited)
            self.all_blocked = all_blocked
            if all_blocked:
                self._open("llm", now)
            elif self.llm_streak >= LLM_FAIL_STREAK:
                if self.llm_last_fail is not None and now - self.llm_last_fail >= LLM_IDLE_CLOSE:
                    # Никто не спрашивал — когда починилось, неизвестно; считаем до последнего отказа.
                    self._close("llm", self.llm_last_fail)
                    self.llm_streak = 0
                    self.llm_fail_since = None
            else:
                self._close("llm", now)
        except Exception:
            pass

    def _open(self, kind: str, start: float) -> None:
        intervals = self.outages.setdefault(kind, [])
        if intervals and intervals[-1][1] is None:
            if start < intervals[-1][0]:
                intervals[-1][0] = start
            return
        if intervals and intervals[-1][1] >= start - 60:
            intervals[-1][1] = None  # тот же сбой продолжился (например, через перезапуск)
        else:
            intervals.append([start, None])
        self.dirty = True

    def _close(self, kind: str, end: float) -> None:
        intervals = self.outages.get(kind)
        if intervals and intervals[-1][1] is None:
            intervals[-1][1] = max(end, intervals[-1][0])
            self.dirty = True

    # --- чтение -----------------------------------------------------------------

    def ongoing(self, kind: str) -> float | None:
        intervals = self.outages.get(kind)
        if intervals and intervals[-1][1] is None:
            return intervals[-1][0]
        return None

    def serious(self, now: float | None = None) -> list[tuple[str, float]]:
        """Сбои, которые длятся SERIOUS_AFTER и дольше: [(вид, с какого момента)]. Только нейросети и база."""
        now = self.clock() if now is None else now
        found = []
        for kind in ("llm", "database"):
            since = self.ongoing(kind)
            if since is None or now - since < SERIOUS_AFTER:
                continue
            if kind == "llm" and not self.all_blocked and (
                    self.llm_last_fail is None or now - self.llm_last_fail >= LLM_IDLE_CLOSE / 3):
                continue  # отказы были, но давно и никто больше не спрашивал — тревожить не о чем
            found.append((kind, since))
        return found

    def summary(self, now: float | None = None) -> Summary:
        now = self.clock() if now is None else now
        start = now - WINDOW
        result = Summary()
        for hour, bucket in self.buckets.items():
            if hour + BUCKET <= start:
                continue
            for key, amount in bucket.items():
                kind, _, detail = key.partition(":")
                if kind == "reply":
                    result.replies[detail] += amount
                elif kind == "fail":
                    result.failures[detail] += amount
                elif kind == "expired":
                    result.expired[detail] += amount
                elif kind == "chat_fail":
                    result.chat_failures += amount
                elif kind == "start":
                    result.starts += amount
        for kind in OUTAGE_KINDS:
            stats = OutageStats()
            for begin, end in self.outages.get(kind, []):
                finish = now if end is None else end
                if finish <= start:
                    continue
                length = finish - max(begin, start)
                stats.count += 1
                stats.total += length
                stats.longest = max(stats.longest, length)
                if end is None:
                    stats.ongoing_since = begin
            result.outages[kind] = stats
        result.limits = [(at, text, until) for at, kind, text, until in self.events if kind == "limit" and at > start]
        result.serious = self.serious(now)
        return result

    # --- хранение ---------------------------------------------------------------

    def prune(self, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        start = now - WINDOW
        self.buckets = {hour: bucket for hour, bucket in self.buckets.items() if hour + BUCKET > start}
        self.events = [item for item in self.events if item[0] > start][-MAX_EVENTS:]
        for kind, intervals in self.outages.items():
            self.outages[kind] = [item for item in intervals if item[1] is None or item[1] > start]

    def to_json(self) -> str:
        self.prune()
        return json.dumps({
            "version": 1,
            "last_seen": self.clock(),
            "buckets": {str(hour): dict(bucket) for hour, bucket in self.buckets.items()},
            "events": self.events,
            "outages": self.outages,
            "llm": {"fail_since": self.llm_fail_since, "last_fail": self.llm_last_fail, "streak": self.llm_streak},
            "meta": self.meta,
        }, ensure_ascii=False)

    @staticmethod
    def read(path: str | os.PathLike[str]) -> str | None:
        """Текст сохранённого файла (можно звать из потока); None — файла нет или он не читается."""
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError:
            return None

    def attach(self, path: str | os.PathLike[str], saved: str | None | object = ...) -> None:
        """Подхватить сохранённое с прошлого запуска (saved — текст файла, если уже прочитан) и записать сам
        запуск. То, что успело накопиться в памяти до этого, не теряется."""
        self.path = Path(path)
        now = self.clock()
        if saved is ...:
            saved = self.read(self.path)
        try:
            data = json.loads(saved) if saved else None
        except ValueError:
            data = None
        if isinstance(data, dict):
            try:
                self._merge(data, now)
            except Exception:
                log.warning("Сводка здоровья: файл %s не прочитан, начинаю заново", self.path.name)
        self.count("start", at=now)
        self.prune(now)

    def _merge(self, data: dict, now: float) -> None:
        for hour, bucket in (data.get("buckets") or {}).items():
            target = self.buckets.setdefault(int(hour), Counter())
            for key, amount in bucket.items():
                target[key] += int(amount)
        self.events = [list(item) for item in data.get("events") or [] if len(item) == 4] + self.events
        last_seen = data.get("last_seen")
        for kind, intervals in (data.get("outages") or {}).items():
            saved = [list(item) for item in intervals if len(item) == 2]
            # Прошлый процесс остановился — что было открыто, закрываем на том, когда его видели живым.
            for item in saved:
                if item[1] is None:
                    item[1] = last_seen if isinstance(last_seen, (int, float)) else item[0]
            self.outages[kind] = saved + self.outages.get(kind, [])
        if isinstance(last_seen, (int, float)) and now - last_seen >= DOWNTIME_MIN:
            self.outages.setdefault("bot", []).append([last_seen, now])
        llm = data.get("llm") or {}
        if llm.get("streak") and not self.llm_streak:
            self.llm_streak = int(llm["streak"])
            self.llm_fail_since = llm.get("fail_since")
            self.llm_last_fail = llm.get("last_fail")
        self.meta.update(data.get("meta") or {})
        self.last_seen = last_seen

    def save(self) -> None:
        """Записать снимок. Вызывать из потока (asyncio.to_thread) или при остановке."""
        if self.path is None:
            return
        payload = self.to_json()
        self.write(self.path, payload)
        self.dirty = False

    @staticmethod
    def write(path: Path, payload: str) -> None:
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)


HEALTH = HealthLog()


# Точечные вызовы из кода бота — короткие и безопасные.
def llm_reply(model: str) -> None:
    HEALTH.llm_reply(model)


def llm_failure(reason: str) -> None:
    HEALTH.llm_failure(reason)


def chat_failure() -> None:
    """Олега позвали, а он не смог ответить в чате."""
    HEALTH.count("chat_fail")


def interaction_expired(kind: str) -> None:
    """Discord не дождался ответа: kind — button, command или response."""
    HEALTH.count(f"expired:{kind}")


# --- текст сводки ---------------------------------------------------------------


def plural(number: int, one: str, few: str, many: str) -> str:
    tail = number % 100
    if 11 <= tail <= 14:
        word = many
    elif number % 10 == 1:
        word = one
    elif 2 <= number % 10 <= 4:
        word = few
    else:
        word = many
    return f"{number} {word}"


def duration_text(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} с"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"


def verdict(summary: Summary) -> str:
    if summary.serious:
        names = ", ".join(OUTAGE_NAMES[kind].lower() for kind, _ in summary.serious)
        return f"🔴 Сейчас серьёзный сбой: {names}"
    if any(stats.ongoing_since for kind, stats in summary.outages.items() if kind != "bot"):
        return "🟡 Сейчас есть сбой, но пока недолгий"
    if summary.troubled():
        return "🟡 За сутки были сбои — подробности ниже"
    return "🟢 За сутки всё спокойно"


def replies_text(summary: Summary) -> str:
    if not summary.reply_total and not summary.failure_total:
        return "Нейросетей за сутки не спрашивали."
    lines = [f"✅ {plural(summary.reply_total, 'ответ', 'ответа', 'ответов')}"]
    for model, amount in summary.replies.most_common(6):
        lines.append(f"· `{model}` — {amount}")
    if len(summary.replies) > 6:
        rest = sum(amount for _, amount in summary.replies.most_common()[6:])
        lines.append(f"· остальные — {rest}")
    if summary.failure_total:
        parts = " · ".join(f"{FAILURE_NAMES.get(kind, kind)} {amount}" for kind, amount in summary.failures.most_common())
        lines.append(f"❌ Без ответа: {summary.failure_total} ({parts})")
    if summary.chat_failures:
        lines.append(f"💬 В чате позвали, а Олег не ответил: {plural(summary.chat_failures, 'раз', 'раза', 'раз')}")
    return "\n".join(lines)


def limits_text(summary: Summary) -> str:
    if not summary.limits:
        return "суточные лимиты не кончались"
    lines = []
    for at, label, until in summary.limits[-6:]:
        back = f", до <t:{int(until)}:t>" if until else ""
        lines.append(f"<t:{int(at)}:t> `{label}`{back}")
    return "\n".join(lines)


def outages_text(summary: Summary, kinds=("llm", "database", "discord", "vpn", "bot")) -> str:
    lines = []
    for kind in kinds:
        stats = summary.outages.get(kind) or OutageStats()
        name = OUTAGE_NAMES[kind]
        if not stats.count:
            lines.append(f"🟢 {name}: без сбоев" if kind != "bot" else "🟢 Этот экземпляр работал без перерывов")
            continue
        mark = "🔴" if stats.ongoing_since else "🟡"
        text = (f"{mark} {name}: {plural(stats.count, 'раз', 'раза', 'раз')}, всего {duration_text(stats.total)}")
        if stats.count > 1:
            text += f", дольше всего {duration_text(stats.longest)}"
        if stats.ongoing_since:
            text += f" — **идёт сейчас** с <t:{int(stats.ongoing_since)}:t>"
        lines.append(text)
    return "\n".join(lines)


def expired_text(summary: Summary) -> str:
    total = sum(summary.expired.values())
    if not total:
        return "все успели"
    parts = " · ".join(f"{EXPIRED_NAMES.get(kind, kind)} {amount}" for kind, amount in summary.expired.most_common())
    return f"{total} ({parts}) — Discord ждёт ответа 3 секунды"


def daily_text(summary: Summary) -> str:
    """Короткий ежедневный пост."""
    lines = [f"**Олег за сутки** — {verdict(summary)[2:]}"]
    lines.append(f"Ответов нейросетей: {summary.reply_total}"
                 + (f", без ответа: {summary.failure_total}" if summary.failure_total else "")
                 + (f", в чате не ответил: {summary.chat_failures}" if summary.chat_failures else ""))
    if summary.replies:
        lines.append("Чаще всех: " + ", ".join(f"`{model}` {amount}" for model, amount in summary.replies.most_common(3)))
    if summary.limits:
        lines.append("Суточные лимиты: " + ", ".join(f"`{label}` <t:{int(at)}:t>" for at, label, _ in summary.limits[-4:]))
    broken = [kind for kind in OUTAGE_KINDS if (summary.outages.get(kind) or OutageStats()).count]
    if broken:
        lines.append(outages_text(summary, broken))
    expired = sum(summary.expired.values())
    if expired:
        lines.append(f"Кнопки и команды не успели ответить: {expired}")
    lines.append("Подробнее — `/oleg-health`.")
    return "\n".join(lines)


def serious_text(found: list[tuple[str, float]], context: str = "") -> str:
    reasons = []
    for kind, since in found:
        if kind == "llm":
            reasons.append(f"нейросети не отвечают с <t:{int(since)}:t> — Олег молчит в чате")
        else:
            reasons.append(f"общая база недоступна с <t:{int(since)}:t> — Олег на локальной копии данных")
    text = "🚨 **Олег: серьёзный сбой больше 10 минут**\n" + "\n".join(f"• {reason}" for reason in reasons)
    if context:
        text += f"\n{context}"
    return text + "\nПодробности — `/oleg-health` на сервере. Следующее уведомление — не раньше чем через час."
