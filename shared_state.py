"""Optional PostgreSQL JSON state; one session owns the bot.

Use a direct/session connection, never a transaction pooler. The same connection
holds the advisory lock and performs every write; a lost session cannot reconnect
and overwrite a newer owner's state. Reconnection rechecks ownership, revision
and the complete durable snapshot before retrying. Local-only caches stay local.

Запасной режим: подключение идёт через туннель VPN бота, не вышло — напрямую. Каждая подтверждённая
запись зеркалится в data/*.json (local_mirror.py): если база недоступна при запуске, бот работает
на этой копии, а когда база вернётся, переносит в неё сделанное без неё (только если базу за это
время никто не менял).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import time
import uuid
import asyncio
from contextlib import contextmanager, nullcontext
from pathlib import Path
from copy import deepcopy

import psycopg
from psycopg.types.json import Jsonb

import local_mirror

log = logging.getLogger("scrimbot.db")

# Через столько миллисекунд простоя сервер закрывает сессию и отпускает замок владельца. Закрывает сервер,
# а не клиент: у пропавшего клиента (сон ноутбука, обрыв сети, убитый процесс) некому разорвать соединение.
# Живой бот после простоя просто переподключается при следующем событии.
IDLE_SESSION_TIMEOUT_MS = 3 * 60 * 1000
# Подключение: таймаут одной попытки и сколько попыток (с паузой). Вместе укладываются в дедлайн
# операции (async_db.OPERATION_TIMEOUT = 20 с).
CONNECT_TIMEOUT = 5
CONNECT_ATTEMPTS = 3
CONNECT_RETRY_DELAY = 1.0
# Сколько ждать, пока сервер закроет нашу же оборванную сессию после смены адреса.
STALE_TERMINATE_WAIT_MS = 3000
# Клиент пропал посреди транзакции — сервер откатывает её и закрывает сессию.
IDLE_IN_TRANSACTION_TIMEOUT_MS = 30 * 1000


# Квитанции событий Discord (защита от повторной доставки) храним столько секунд, а не вечно: иначе служебная
# строка базы растёт с каждым сообщением в чате, каждая запись переписывает её целиком, а чтение при запуске
# становится тяжёлым и упирается в лимит времени. Повторная доставка приходит в пределах минут.
RECEIPT_TTL = 3600
INSTANCE_FILE = ".shared-instance.json"
INSTANCE_LOCK = ".shared-instance.lock"


_INSTANCE_LOCKS: dict[str, int] = {}


def _hold_instance_lock(path: Path) -> bool:
    """Замок файла на всё время жизни процесса: второй живой процесс бота с той же папкой на этой машине
    его не получит. Процесс умер или перезапустился через exec — замок снят (дескриптор закрывается)."""
    key = str(path.resolve())
    if key in _INSTANCE_LOCKS:
        return True
    try:
        import fcntl
    except ImportError:
        return False
    fd = os.open(key, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    _INSTANCE_LOCKS[key] = fd
    return True


def local_instance_id(directory) -> str | None:
    """Постоянный ID бота на этой машине (контейнере). С ним при запуске бот узнаёт свою же сессию прошлого
    запуска (процесс упал или перезапустился, а сессия через VPN ещё висит и держит замок) и сразу закрывает
    её, а не ждёт 3 минуты. Привязан к имени машины: скопированная папка data/ чужой ID не даст.

    Сессию с этим ID бот закрывает, только если она точно мертва: ID выдаётся лишь процессу, который держит
    файловый замок INSTANCE_LOCK. Если на этой машине с той же папкой уже работает другой процесс бота,
    замок у него — тогда None (без постоянного ID чужую живую сессию не тронем)."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if not _hold_instance_lock(directory / INSTANCE_LOCK):
        return None
    path = directory / INSTANCE_FILE
    host = socket.gethostname()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("host") == host and isinstance(data.get("id"), str) and len(data["id"]) == 12:
            return data["id"]
    except (OSError, ValueError, AttributeError):
        pass
    value = uuid.uuid4().hex[:12]
    path.write_text(json.dumps({"host": host, "id": value}), encoding="utf-8")
    return value


# Доверенные корневые сертификаты для проверки базы в туннеле (Neon — публичный центр сертификации).
CA_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")


def ca_bundle() -> str:
    for path in CA_BUNDLES:
        if Path(path).is_file():
            return path
    return "system"  # libpq ≥ 16: системное хранилище OpenSSL


class SharedStateError(RuntimeError):
    pass


class SharedStateDeadline(SharedStateError):
    """Операция не уложилась в срок: её поток брошен (libpq/DNS не прервать) и может висеть дальше."""


class _AlreadyClaimed(Exception):
    """Событие Discord уже принято (повторная доставка)."""


def digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class SharedState:
    def __init__(self, dsn: str, namespace: str, directory: str | Path, names, on_failure=None,
                 tunnel_port: int | None = None, instance_id: str | None = None, app_suffix: str | None = ""):
        if not namespace or len(namespace) > 100:
            raise ValueError("SHARED_STATE_KEY must contain 1–100 characters")
        self.namespace = namespace
        self.directory = Path(directory).resolve()
        self.names = frozenset(names)
        self.on_failure = on_failure
        self.owned = False
        self.failed = False
        self._closed = False
        self._ready = False
        self._revision = None
        self._dsn = dsn
        # Через туннель VPN бота: TCP идёт на 127.0.0.1:tunnel_port, а имя хоста из DSN остаётся для SNI
        # и проверки сертификата (libpq: host + hostaddr). Туннель не отвечает — подключаемся напрямую.
        self._tunnel_port = tunnel_port
        self.via_tunnel = False
        # Системный DNS не ответил — подключились по адресу от запасного резолвера (netroute), для /oleg-status.
        self.hostaddr_used = False
        # Метка силы в application_name (netroute.STRONG_MARK): по ней резервный экземпляр видит, у кого Gemini.
        # None — вычислять заново при каждом подключении.
        self.app_suffix = app_suffix
        # Зеркало в data/*.json: включает бот после сверки при запуске (reconcile_offline).
        self.mirror = False
        self._mirror_digests: dict[str, str] = {}
        # Постоянный ID (local_instance_id) — замок, который держит прошлый запуск этого же бота, забираем сразу.
        self.instance_id = instance_id or uuid.uuid4().hex[:12]
        self._reclaim_own = instance_id is not None
        self._stop = threading.Event()
        self._failure_notified = threading.Event()
        self.async_lock = asyncio.Lock()
        self.runtime = False
        self._mutex = threading.RLock()
        self._saved = {}
        self.key = int.from_bytes(hashlib.sha256(namespace.encode()).digest()[:8], "big", signed=True)
        try:
            parameters = psycopg.conninfo.conninfo_to_dict(dsn)
            host = parameters.get("host", "")
            if "-pooler" in host:
                raise SharedStateError("Use Neon's direct connection, not its transaction pooler")
            if host not in ("localhost", "127.0.0.1", "::1") and not host.startswith("/"):
                if parameters.get("sslmode") not in ("require", "verify-ca", "verify-full"):
                    raise SharedStateError("Remote PostgreSQL requires TLS: sslmode=require or verify-full")
            self.connection = self._connect()
        except psycopg.Error as error:
            raise SharedStateError(f"Shared database connection failed ({type(error).__name__}, "
                                   f"SQLSTATE {error.sqlstate or 'unavailable'}); local fallback is disabled") from None

    def _connect(self):
        """Новое соединение. Несколько попыток: VPN бота при смене сервера перезапускает Xray, и туннель
        к базе на пару секунд закрыт — это не повод останавливать бота. Туннель не отвечает (VPN не
        подключился) — следующая попытка идёт напрямую, обычным интернетом."""
        from netroute import DATABASE, DIRECT, VPN
        routes = self._routes()
        for attempt, route in enumerate(routes):
            self._check_stopped()
            direct = "hostaddr" not in route
            params = dict(route)
            if direct and (hostaddr := self._fallback_hostaddr()):
                params["hostaddr"] = hostaddr  # имя остаётся в host: по нему проверяется сертификат
            try:
                connection = self._connect_once(params)
            except psycopg.OperationalError:
                if self._tunnel_port:
                    DATABASE.failed(DIRECT if direct else VPN)
                if attempt == len(routes) - 1:
                    raise
                time.sleep(CONNECT_RETRY_DELAY)
                continue
            if self._tunnel_port and direct and (self.via_tunnel or attempt):
                log.warning("Общая база: туннель VPN бота не отвечает — подключился напрямую")
            if self._tunnel_port and not direct and DATABASE.current == DIRECT:
                log.info("Общая база: туннель VPN бота снова работает")
            self.via_tunnel = not direct
            self.hostaddr_used = "hostaddr" in params and direct
            if self._tunnel_port:  # выбор есть только при туннеле: без него все попытки напрямую
                DATABASE.ok(DIRECT if direct else VPN)
            return connection

    def _fallback_hostaddr(self) -> str | None:
        """Адрес базы от запасного DNS, если системный не отвечает (после смены сети в Docker), иначе None."""
        from netroute import libpq_hostaddr
        try:
            host = str(psycopg.conninfo.conninfo_to_dict(self._dsn).get("host") or "")
        except psycopg.Error:
            return None
        if "," in host:
            return None
        return libpq_hostaddr(host)

    def _routes(self) -> list[dict]:
        """Параметры каждой попытки: туннель, напрямую, снова туннель. Без туннеля — все напрямую."""
        tunnel = self._tunnel_params()
        if not tunnel:
            return [{}] * CONNECT_ATTEMPTS
        from netroute import DATABASE, DIRECT
        pair = [tunnel, self._fallback_params()]
        if DATABASE.current == DIRECT:
            pair.reverse()  # туннель недавно не отвечал, а напрямую работало — с него и начинаем
        return (pair * CONNECT_ATTEMPTS)[:CONNECT_ATTEMPTS]

    def _fallback_params(self) -> dict:
        """Напрямую вместо туннеля — с той же проверкой сертификата (verify-full), что и в туннеле.
        Иначе подменный узел мог бы нарочно сломать туннель, чтобы бот перешёл на sslmode=require из DSN
        (шифрование без проверки, с кем говорим), и выдать себя за базу."""
        params = {"sslmode": "verify-full"}
        if not psycopg.conninfo.conninfo_to_dict(self._dsn).get("sslrootcert"):
            params["sslrootcert"] = ca_bundle()
        return params

    def _tunnel_params(self) -> dict:
        """Через туннель VPN бота трафик проходит через сервер из чужой подписки. sslmode=require только
        шифрует и не проверяет, с кем говорим: подменный узел мог бы выдать себя за базу и узнать пароль.
        Поэтому в туннеле — только verify-full: сертификат от доверенного центра и имя хоста из DSN."""
        if not self._tunnel_port:
            return {}
        params = {"hostaddr": "127.0.0.1", "port": self._tunnel_port, "sslmode": "verify-full"}
        if not psycopg.conninfo.conninfo_to_dict(self._dsn).get("sslrootcert"):
            params["sslrootcert"] = ca_bundle()
        return params

    def _connect_once(self, tunnel: dict | None = None):
        tunnel = tunnel or {}
        connection = psycopg.connect(
            self._dsn, autocommit=True, connect_timeout=CONNECT_TIMEOUT, **tunnel,
            # idle_session_timeout: сессия, чей клиент пропал без закрытия соединения (сон ноутбука, обрыв
            # сети), иначе часами держит advisory-замок, и ни один бот не может запуститься. Живой владелец
            # после простоя просто переподключается и заново берёт замок (_reconnect, SQLSTATE 57P05).
            options=(f"-c statement_timeout=10000 -c lock_timeout=5000"
                     f" -c idle_session_timeout={IDLE_SESSION_TIMEOUT_MS}"
                     f" -c idle_in_transaction_session_timeout={IDLE_IN_TRANSACTION_TIMEOUT_MS}"),
            keepalives_idle=10, keepalives_interval=2, keepalives_count=3, tcp_user_timeout=15000,
            application_name=f"oleg:{self.instance_id}{self._label_suffix()}"[:63],
        )
        if self._stop.is_set():
            connection.close()
            self._check_stopped()
        return connection

    def _label_suffix(self) -> str:
        """Метка силы: задана явно или (None) — по текущему состоянию Gemini на каждом подключении."""
        suffix = getattr(self, "app_suffix", "")
        if suffix is None:
            from netroute import application_suffix
            return application_suffix()
        return suffix

    def _check_stopped(self):
        if self._stop.is_set():
            raise SharedStateError("Database worker invalidated; restart and reload required")

    def invalidate(self, notify=True):
        """Lock-free: the event loop must not wait behind a stuck libpq/RLock call."""
        self._stop.set()
        self.failed = True
        if notify and not self._failure_notified.is_set():
            self._failure_notified.set()
            if self.on_failure:
                self.on_failure()

    async def arun(self, method, *args):
        from async_db import bounded_call, OPERATION_TIMEOUT
        async def execute():
            self._check_stopped()
            return await bounded_call(lambda: getattr(self, method)(*args), timeout=OPERATION_TIMEOUT,
                                      invalidate=self.invalidate)
        try:
            async with self.async_lock:
                return await execute()
        except asyncio.CancelledError:
            # A caller may already have changed its dictionary before waiting for
            # the serialization lock. Do not let later saves persist cancelled work.
            self.invalidate()
            raise

    async def aclose(self):
        from async_db import bounded_call, CLOSE_TIMEOUT
        self.invalidate(notify=False)
        try:
            await bounded_call(self.close, timeout=CLOSE_TIMEOUT)
        except SharedStateError:
            pass  # process exit closes its sockets; never wait indefinitely for a worker

    def _abort(self, message):
        self.invalidate()
        self.connection.close()
        raise SharedStateError(message) from None

    def _disconnected(self, error):
        return (self.connection.closed or self.connection.broken or
                isinstance(error, psycopg.InterfaceError) or
                isinstance(error, psycopg.OperationalError) and
                (error.sqlstate is None or error.sqlstate.startswith("08") or
                 error.sqlstate in ("57P01", "57P02", "57P03", "57P05")))

    def _read_state(self):
        self._check_stopped()
        # Квитанции событий не нужны для чтения — не тащим их по сети.
        rows = dict(self.connection.execute(
            "SELECT name, CASE WHEN name = '_schema' THEN data - 'receipts' ELSE data END"
            " FROM oleg_state WHERE namespace=%s", (self.namespace,)).fetchall())
        self._check_stopped()
        schema = rows.get("_schema", {})
        if schema.get("version") != 2 or type(schema.get("revision")) is not int:
            self._abort("Shared namespace requires schema 2; initialize from a verified export")
        return {name: data for name, data in rows.items() if name in self.names}, schema

    def _reconnect(self, pending=None):
        """One on-demand reconnect. Never replay a mutation against a different snapshot.

        pending is (operation UUID, complete expected post-commit state). A matching
        receipt plus exact readback resolves a lost COMMIT acknowledgement without
        executing the mutation again. The same revision and old snapshot prove that
        it was not committed and that one retry is safe.
        """
        self._check_stopped()
        self.connection.close()
        self.connection = self._connect()
        if self.owned:
            self._check_stopped()
            acquired = self._take_lock(reclaim=True)
            self._check_stopped()
            if not acquired:
                self._abort("Another bot owns the database after reconnect; this instance is stopping")
            current, schema = self._read_state()
            if self._ready:
                if pending is not None:
                    operation, expected = pending
                    if (schema["revision"] == self._revision + 1 and
                            schema.get("operation") == operation and current == expected):
                        self._saved = deepcopy(current)
                        self._revision = schema["revision"]
                        return True  # committed, acknowledgement was lost
                if schema["revision"] != self._revision or current != self._saved:
                    self._abort("Shared state changed on another host; stale action rejected, restart and reload required")
            self._saved = deepcopy(current)
            self._revision = schema["revision"]
            self._ready = True
        return False

    def _lock_key_parts(self) -> tuple[int, int]:
        key = self.key & 0xFFFFFFFFFFFFFFFF
        return key >> 32, key & 0xFFFFFFFF

    def _lock_after_reconnect(self) -> bool:
        return self._take_lock(reclaim=True)

    def _take_lock(self, reclaim: bool) -> bool:
        """Берёт замок. reclaim — замок может держать наша же оборванная сессия: сменился адрес (VPN
        переключил сервер, включили или выключили VPN) или прошлый запуск этого бота упал, а его сессия
        через VPN-сервер ещё жива. Это мы (то же application_name), а не другой бот: закрываем её и
        забираем замок, вместо того чтобы останавливаться или ждать."""
        if self.connection.execute("SELECT pg_try_advisory_lock(%s)", (self.key,)).fetchone()[0]:
            return True
        if not reclaim:
            return False
        classid, objid = self._lock_key_parts()
        stale = [row[0] for row in self.connection.execute("""SELECT a.pid
            FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
            WHERE l.locktype = 'advisory' AND l.granted AND l.classid = %s AND l.objid = %s AND l.objsubid = 1
              AND (a.application_name = %s OR a.application_name LIKE %s) AND a.pid <> pg_backend_pid()""",
            (classid, objid, f"oleg:{self.instance_id}", f"oleg:{self.instance_id} %")).fetchall()]
        if not stale:
            return False  # замок у другого экземпляра — его не трогаем
        log.warning("Общая база: закрываю своё оборванное подключение, которое ещё держит замок")
        for pid in stale:
            self.connection.execute("SELECT pg_terminate_backend(%s, %s)", (pid, STALE_TERMINATE_WAIT_MS))
        for _ in range(10):
            self._check_stopped()
            if self.connection.execute("SELECT pg_try_advisory_lock(%s)", (self.key,)).fetchone()[0]:
                return True
            time.sleep(0.2)
        return False

    def _read(self, operation):
        with self._access():
            try:
                return operation()
            except psycopg.Error as error:
                if not self._disconnected(error):
                    raise
                self._reconnect()
                return operation()

    @contextmanager
    def _access(self):
        with self._mutex:
            if self.failed or self._closed:
                raise SharedStateError("Shared database session is unavailable; restart and reload required")
            try:
                yield self.connection
            except psycopg.Error as error:
                self._abort(f"Shared database operation failed ({type(error).__name__}, "
                            f"SQLSTATE {error.sqlstate or 'unavailable'}); outcome may require readback")
            except SharedStateError:
                if self._stop.is_set():
                    self.connection.close()
                raise

    def ensure_schema(self):
        """Explicit administrative initialization, not an automatic production migration."""
        with self._access() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS oleg_state (
                namespace text NOT NULL, name text NOT NULL,
                data jsonb NOT NULL CHECK (jsonb_typeof(data) = 'object'),
                PRIMARY KEY (namespace, name))""")

    def acquire(self) -> bool:
        with self._access() as conn:
            if not self.owned:
                self.owned = self._take_lock(reclaim=self._reclaim_own)
                self._check_stopped()
            return self.owned

    def lock_holder(self) -> str:
        """Кто держит замок (для лога ожидающего экземпляра): имя приложения и сколько сессия простаивает.
        Адреса не выводим."""
        classid, objid = self._lock_key_parts()
        with self._access() as conn:
            row = conn.execute("""SELECT a.application_name, a.state,
                    EXTRACT(EPOCH FROM now() - a.backend_start)::int, EXTRACT(EPOCH FROM now() - a.state_change)::int
                FROM pg_locks l LEFT JOIN pg_stat_activity a ON a.pid = l.pid
                WHERE l.locktype = 'advisory' AND l.granted AND l.classid = %s AND l.objid = %s AND l.objsubid = 1""",
                (classid, objid)).fetchone()
        if row is None:
            return "никто (замок только что освободился)"
        name, state, age, idle = row
        if name is None:
            return "сессия другого пользователя базы"
        return f"{name}, подключён {age} с назад, состояние {state}, без активности {idle} с"

    def holder(self) -> dict | None:
        """Кто держит замок: имя подключения (с меткой силы), состояние и сколько секунд без активности."""
        classid, objid = self._lock_key_parts()
        with self._access() as conn:
            row = conn.execute("""SELECT a.application_name, a.state,
                    EXTRACT(EPOCH FROM now() - a.state_change)::int
                FROM pg_locks l LEFT JOIN pg_stat_activity a ON a.pid = l.pid
                WHERE l.locktype = 'advisory' AND l.granted AND l.classid = %s AND l.objid = %s AND l.objsubid = 1""",
                (classid, objid)).fetchone()
        if row is None:
            return None
        name, state, idle = row
        return {"name": name, "state": state, "idle": idle}

    def take_over_idle(self, weak_names_like: str, strong_mark: str, min_idle: int) -> bool:
        """Сильный экземпляр забирает базу у слабого, который простаивает дольше min_idle секунд: закрывает его
        сессию (так же сервер закрывает её сам после IDLE_SESSION_TIMEOUT_MS простоя) и берёт замок.
        Слабый при следующем событии увидит чужой замок и уйдёт в резерв (_reconnect → _abort). Сессию в
        работе (не idle) или с меткой силы не трогаем. True — замок наш."""
        classid, objid = self._lock_key_parts()
        with self._access() as conn:
            if self.owned:
                return True
            terminated = conn.execute("""SELECT pg_terminate_backend(a.pid, %s)
                FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
                WHERE l.locktype = 'advisory' AND l.granted AND l.classid = %s AND l.objid = %s AND l.objsubid = 1
                  AND a.application_name LIKE %s AND a.application_name NOT LIKE %s
                  AND a.state = 'idle' AND now() - a.state_change > make_interval(secs => %s::float8)
                  AND a.pid <> pg_backend_pid()""",
                (STALE_TERMINATE_WAIT_MS, classid, objid, weak_names_like, f"%{strong_mark}", min_idle)).fetchall()
            if not terminated:
                return False
            for _ in range(10):
                self._check_stopped()
                if conn.execute("SELECT pg_try_advisory_lock(%s)", (self.key,)).fetchone()[0]:
                    self.owned = True
                    return True
                time.sleep(0.2)
            return False

    def ping(self):
        """Лёгкий запрос после смены сети: оборванное соединение переподключится сейчас, а не на первом нажатии."""
        with self._mutex:
            if not self.owned or not self._ready:
                return
            self._read(lambda: self.connection.execute("SELECT 1").fetchone())

    def require_initialized(self):
        self.snapshot()

    def handles(self, path: Path) -> bool:
        return path.resolve().parent == self.directory and path.name in self.names

    def snapshot(self) -> dict:
        with self._mutex:
            current, schema = self._read(self._read_state)
            if self.owned and self._ready and (schema["revision"] != self._revision or current != self._saved):
                self._abort("Shared state changed outside the writer; restart and reload required")
            self._saved = deepcopy(current)
            self._revision = schema["revision"]
            self._ready = True
            return current

    def load(self, name: str) -> dict:
        return self.snapshot().get(name, {})

    def check_owner(self):
        """On actual work only, never a timer: fence Discord effects as well as writes."""
        with self._mutex:
            if not self.owned:
                raise SharedStateError("This process does not own the shared-state lock")
            if not self._ready:
                self.require_initialized()
            row = self._read(lambda: self.connection.execute(
                "SELECT data->>'version', data->>'revision' FROM oleg_state WHERE namespace=%s AND name='_schema'",
                (self.namespace,)).fetchone())
            if row != ("2", str(self._revision)):
                self._abort("Shared revision changed; this instance must reload before doing work")

    def claim_event(self, event_key: str) -> bool:
        """Durable admission before Discord callbacks; duplicate gateway delivery is skipped.
        Одним запросом: проверка владения (ревизия), квитанции и запись — у Discord на ответ всего 3 с,
        а каждый лишний запрос через VPN стоит сотни миллисекунд."""
        with self._mutex:
            return self._save({}, event_key=event_key)

    def save(self, entries: dict):
        with self._mutex:
            self._save(entries)

    def _save(self, entries: dict, event_key=None) -> bool:
        if not self.owned:
            raise SharedStateError("This process does not own the shared-state lock")
        if self.failed or self._closed:
            raise SharedStateError("Shared database session is unavailable; restart and reload required")
        if not set(entries) <= self.names or not all(isinstance(data, dict) for data in entries.values()):
            raise ValueError("Invalid shared-state entries")
        if not self._ready:
            self.require_initialized()
        entries = deepcopy({name: data for name, data in entries.items() if data != self._saved.get(name)})
        if not entries and event_key is None:
            return True
        # Только квитанция события (данные не меняются) — без копии всего состояния на каждое сообщение.
        expected = self._saved
        if entries:
            expected = deepcopy(self._saved)
            expected.update(entries)
        operation = uuid.uuid4().hex
        with self._access():
            for attempt in range(2):
                try:
                    if event_key is None:
                        self._commit(entries, operation)
                    else:
                        self._commit(entries, operation, event_key)
                except psycopg.Error as error:
                    if not self._disconnected(error):
                        raise
                    if self._reconnect((operation, expected)):
                        self._mirror(entries)
                        return True  # exact intended state already committed, no second mutation
                    if attempt:
                        self._abort("Database disconnected twice; operation was not committed, retry after restart")
                except _AlreadyClaimed:
                    return False
                except SharedStateError:
                    self._abort("Shared revision changed; stale transaction rejected, restart and reload required")
                else:
                    self._saved = expected
                    self._revision += 1
                    self._mirror(entries)
                    return True

    def _commit(self, entries, operation, event_key=None):
        """Одна транзакция. Запросы уходят пачкой (pipeline): через VPN каждый обмен с базой — сотни
        миллисекунд, а у Discord на ответ кнопке всего 3 секунды. Только квитанция события, без данных, —
        одним запросом без транзакции (он и так атомарен)."""
        self._check_stopped()
        if not entries:
            row = self._bump_revision(operation, event_key)
        else:
            with self._batch(), self.connection.transaction():
                self._write_entries(entries)
                self._check_stopped()
                row = self._bump_revision(operation, event_key)
        if row is None:
            if event_key is not None and self._receipt_exists(event_key):
                raise _AlreadyClaimed()
            raise SharedStateError("Shared revision changed; stale transaction rejected")
        self._check_stopped()

    def _batch(self):
        return self.connection.pipeline() if psycopg.Pipeline.is_supported() else nullcontext()

    def _bump_revision(self, operation, event_key):
        """Новая ревизия, если база не менялась с нашей (это и проверка владения). С event_key — ещё и
        квитанция события (если её нет; старше RECEIPT_TTL — выбрасываются)."""
        return self.connection.execute("""UPDATE oleg_state SET data = data ||
            jsonb_build_object('version', 2, 'revision', %(revision)s, 'operation', %(operation)s::text) ||
            CASE WHEN %(key)s::text IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('receipts',
              (SELECT COALESCE(jsonb_object_agg(e.key, e.value), '{}'::jsonb)
                 FROM jsonb_each(COALESCE(data->'receipts', '{}'::jsonb)) AS e
                WHERE jsonb_typeof(e.value) = 'number'
                  AND (e.value)::numeric > EXTRACT(EPOCH FROM now()) - %(ttl)s)
              || jsonb_build_object(%(key)s::text, floor(EXTRACT(EPOCH FROM now()))::bigint)) END
            WHERE namespace=%(namespace)s AND name='_schema' AND (data->>'revision')::bigint=%(current)s
              AND (%(key)s::text IS NULL OR NOT COALESCE(data->'receipts', '{}'::jsonb) ? %(key)s::text)
            RETURNING name""", {"revision": self._revision + 1, "operation": operation, "key": event_key,
                                "ttl": RECEIPT_TTL, "namespace": self.namespace,
                                "current": self._revision}).fetchone()

    def _receipt_exists(self, event_key) -> bool:
        """Запись не прошла: событие уже обработано (дубль) — или ревизия сменилась (тогда False)."""
        row = self.connection.execute(
            "SELECT data->>'revision', COALESCE(data->'receipts', '{}'::jsonb) ? %s"
            " FROM oleg_state WHERE namespace=%s AND name='_schema'", (event_key, self.namespace)).fetchone()
        return row is not None and row[0] == str(self._revision) and bool(row[1])

    def _write_entries(self, entries):
        for name, data in entries.items():
            self._check_stopped()
            self.connection.execute("""INSERT INTO oleg_state (namespace, name, data) VALUES (%s, %s, %s)
                ON CONFLICT (namespace, name) DO UPDATE SET data=EXCLUDED.data""",
                         (self.namespace, name, Jsonb(data)))

    # --- запасная копия в data/*.json -------------------------------------------------

    def _mirror(self, entries: dict):
        """Записанное в базу — ещё и в локальные файлы. Ошибка диска не мешает работе с базой."""
        if not self.mirror or not entries:
            return
        try:
            self._mirror_digests = local_mirror.write(
                self.directory, self.namespace, self.names,
                {name: self._saved.get(name, {}) for name in entries}, self._mirror_digests)
        except (OSError, ValueError, TypeError) as error:
            log.warning("Не удалось обновить локальную копию базы (%s)", type(error).__name__)

    def reconcile_offline(self) -> str | None:
        """При запуске: перенести в базу то, что бот сделал без неё, затем записать полную локальную копию
        и включить зеркалирование. Возвращает сообщение для лога (или None — делать было нечего)."""
        with self._mutex:
            current = self.snapshot()
            message = local_mirror.reconcile(self.directory, self.namespace, self.names, current, self.save)
            try:
                self._mirror_digests = local_mirror.write(
                    self.directory, self.namespace, self.names,
                    {name: self._saved.get(name, {}) for name in self.names}, {})
            except (OSError, ValueError, TypeError) as error:
                log.warning("Не удалось записать локальную копию базы (%s)", type(error).__name__)
            self.mirror = True
            return message

    def initialize(self, entries: dict):
        if not self.owned:
            raise SharedStateError("Stop the active bot before initialization")
        if not set(entries) <= self.names or not all(isinstance(data, dict) for data in entries.values()):
            raise ValueError("Invalid shared-state entries")
        # Administrative initialization is deliberately not auto-retried.
        with self._access() as conn, conn.transaction():
            if conn.execute("SELECT 1 FROM oleg_state WHERE namespace=%s LIMIT 1", (self.namespace,)).fetchone():
                raise SharedStateError("Namespace already contains data; initialization refuses to overwrite it")
            self._write_entries(entries)
            conn.execute("INSERT INTO oleg_state VALUES (%s, '_schema', %s)",
                         (self.namespace, Jsonb({"version": 2, "revision": 0, "operation": None})))
        self._saved = deepcopy(entries)
        self._revision = 0
        self._ready = True

    def close(self):
        with self._mutex:
            self.connection.close()
            self.owned = False
            self._closed = True


def database_ready(dsn: str, namespace: str, directory, names, tunnel_port: int | None = None,
                   instance_id: str | None = None) -> bool:
    """Можно ли вернуться на общую базу: она отвечает и либо свободна и готова, либо её держит другой
    экземпляр бота (тогда работать должен он). Соединение сразу закрывается — замок не удерживается."""
    try:
        backend = SharedState(dsn, namespace, directory, names, tunnel_port=tunnel_port, instance_id=instance_id)
    except SharedStateError:
        return False
    try:
        if not backend.acquire():
            return True
        backend.require_initialized()
        return True
    except (SharedStateError, psycopg.Error):
        return False
    finally:
        try:
            backend.close()
        except psycopg.Error:
            pass
