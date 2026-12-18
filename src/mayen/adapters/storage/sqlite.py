"""SQLite deposu (§11.6): tek dosya, tek sahip, WAL; şema sürümlü, sözlük `ports`'tan.

Süreçte tek bağlantı vardır ve bir kilitle sıraya girer; SQLite'ta yazmalar WAL'da da tek
yazarlıdır, bağlantı çoğaltmak yalnızca kilit beklemesini hataya çevirir. Bunun karşılığı tek
kuraldır: bir transaction asla bir LLM ya da HTTP çağrısını kapsamaz.

`autocommit=True` altında `Connection.commit()`/`.rollback()` sessizce hiçbir şey yapmaz;
transaction düz `BEGIN`/`COMMIT`/`ROLLBACK` SQL'iyle yönetilir. `executescript` örtük COMMIT
yaptığı için kullanılmaz; migration'lar ifade ifade aynı transaction'da çalışır.
"""

import fcntl
import json
import sqlite3
import struct
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Self
from uuid import UUID

from mayen.ports.dnd import DndWindow
from mayen.ports.events import Event, EventId, EventKind, Header, parse_stamp, stamp
from mayen.ports.forget import Erased
from mayen.ports.memory import Fact, NewFact, NewSummary, Summary
from mayen.ports.notes import Note
from mayen.ports.people import DeviceId, DevicePairedError, OwnerExistsError, Person, Voiceprint
from mayen.ports.reflexes import (
    DedupMode,
    NewReflex,
    Reflex,
    ReflexAction,
    ReflexKind,
    ReflexStatus,
)
from mayen.ports.timers import Timer, TimerState
from mayen.ports.tools import Role, Sensitivity, Status
from mayen.ports.transcript import Party, Utterance, UtteranceId
from mayen.ports.triggers import Priority, TurnId

# Ayrı bir bağlantının (yedek gibi) tuttuğu yazma kilidi için beklenecek süre.
BUSY_TIMEOUT_MS = 5_000


class StorageError(Exception):
    """Veritabanı beklenen durumda değil; sessizce devam edilmez (§14)."""


def check_in(column: str, vocabulary: type[StrEnum]) -> str:
    """Saklanan sözlüğün CHECK kısıtı (§11.6). Açılışta veritabanındakiyle karşılaştırılır."""
    values = ", ".join(f"'{v.value}'" for v in vocabulary)
    return f"CHECK ({column} IN ({values}))"


# Hangi tablonun hangi sütunu hangi sözlüğe bağlı. Sözlük büyüyünce açılış kırılır ve kısıtı
# yeniden kuran bir migration gerekir; eski kısıt, yeni değeri yazma anında reddederdi.
VOCABULARIES: Sequence[tuple[str, str, type[StrEnum]]] = (
    ("events", "kind", EventKind),
    ("events", "status", Status),
    ("notes", "sensitivity", Sensitivity),
    ("timers", "priority", Priority),
    ("timers", "sensitivity", Sensitivity),
    ("timers", "state", TimerState),
    ("people", "role", Role),
    ("utterances", "party", Party),
    ("utterances", "role", Role),
    ("facts", "sensitivity", Sensitivity),
    ("reflexes", "kind", ReflexKind),
    ("reflexes", "status", ReflexStatus),
    ("reflexes", "dedup", DedupMode),
    ("reflexes", "priority", Priority),
    ("reflexes", "sensitivity", Sensitivity),
)


def _events_tables(events: str, related: str) -> list[str]:
    """Olay kaydının iki tablosu, verilen adlarla; sözlük güncel `EventKind`'den."""
    return [
        f"""CREATE TABLE {events} (
            seq INTEGER PRIMARY KEY,
            id TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL {check_in("kind", EventKind)},
            source TEXT NOT NULL,
            time TEXT NOT NULL,
            session TEXT,
            turn_id TEXT,
            duration_s REAL,
            status TEXT {check_in("status", Status)},
            body TEXT NOT NULL
        ) STRICT""",
        # İlgili kayıtlar ayrı tabloda: sil, bir kaydın kopyalarını dizinle bulur (§11.4).
        f"""CREATE TABLE {related} (
            event_seq INTEGER NOT NULL REFERENCES {events} (seq) ON DELETE CASCADE,
            record_id TEXT NOT NULL,
            PRIMARY KEY (event_seq, record_id)
        ) STRICT""",
    ]


_EVENTS_INDEXES = (
    "CREATE INDEX events_time ON events (time, seq)",
    "CREATE INDEX events_session ON events (session, time, seq)",
    "CREATE INDEX events_turn ON events (turn_id, time, seq)",
    "CREATE INDEX event_related_record ON event_related (record_id)",
)


def rebuild_events() -> list[str]:
    """`EventKind` büyüyünce olay tablolarını yeni kısıtla yeniden kurar; satırlar korunur.

    SQLite bir kısıtı yerinde değiştiremez. Bağlı tablo önce yenisine taşınır ve eskisi
    düşürülür; eski olay tablosu ancak ondan sonra düşer, yoksa yabancı anahtarın silme
    zinciri ilgili kayıtları silerdi. Ad değişince SQLite, yeni bağlı tablonun anahtarını da
    yeni ada çevirir.
    """
    return [
        *_events_tables("events_new", "event_related_new"),
        "INSERT INTO events_new SELECT * FROM events",
        "INSERT INTO event_related_new SELECT * FROM event_related",
        "DROP TABLE event_related",
        "DROP TABLE events",
        "ALTER TABLE events_new RENAME TO events",
        "ALTER TABLE event_related_new RENAME TO event_related",
        *_EVENTS_INDEXES,
    ]


def _timers_table(name: str) -> str:
    return f"""CREATE TABLE {name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            due TEXT NOT NULL,
            text TEXT NOT NULL,
            priority TEXT NOT NULL {check_in("priority", Priority)},
            tolerance_s REAL NOT NULL CHECK (tolerance_s >= 0),
            sensitivity TEXT NOT NULL {check_in("sensitivity", Sensitivity)},
            person_id TEXT,
            state TEXT NOT NULL {check_in("state", TimerState)}
        ) STRICT"""


def rebuild_timers() -> list[str]:
    """`TimerState` büyüyünce zamanlayıcı tablosunu yeniden kurar; satırlar korunur."""
    return [
        _timers_table("timers_new"),
        "INSERT INTO timers_new SELECT * FROM timers",
        "DROP TABLE timers",
        "ALTER TABLE timers_new RENAME TO timers",
        "CREATE INDEX timers_state ON timers (state, due, id)",
    ]


# Sürüm = sıradaki yeri (1'den başlar). Uygulanmış bir migration değiştirilmez; düzeltme
# yeni bir migration'dır.
MIGRATIONS: Sequence[Sequence[str]] = (
    (*_events_tables("events", "event_related"), *_EVENTS_INDEXES),
    (
        # AUTOINCREMENT: silinmiş bir kaydın numarası yeniden verilmez; verilseydi eski
        # numarayla yapılan bir silme yeni kaydı silerdi.
        f"""CREATE TABLE notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            sensitivity TEXT NOT NULL {check_in("sensitivity", Sensitivity)}
        ) STRICT""",
        f"""CREATE TABLE timers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            due TEXT NOT NULL,
            text TEXT NOT NULL,
            priority TEXT NOT NULL {check_in("priority", Priority)},
            tolerance_s REAL NOT NULL CHECK (tolerance_s >= 0),
            sensitivity TEXT NOT NULL {check_in("sensitivity", Sensitivity)},
            person_id TEXT,
            state TEXT NOT NULL {check_in("state", TimerState)}
        ) STRICT""",
        "CREATE INDEX timers_state ON timers (state, due, id)",
    ),
    (
        f"""CREATE TABLE people (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            role TEXT NOT NULL {check_in("role", Role)},
            language TEXT NOT NULL,
            address_as TEXT
        ) STRICT""",
        # Tek sahip veritabanında da zorlanır: kurulum komutunun denetimi tek başına bir
        # yarışı engellemez (§10.2).
        "CREATE UNIQUE INDEX people_one_owner ON people (role)"
        f" WHERE role = '{Role.OWNER.value}'",
        # Cihaz birincil anahtar: bir cihaz en çok bir kişinin kişisel cihazıdır (§10.1).
        """CREATE TABLE devices (
            id TEXT PRIMARY KEY,
            person_id INTEGER NOT NULL REFERENCES people (id) ON DELETE CASCADE
        ) STRICT""",
        "CREATE INDEX devices_person ON devices (person_id, id)",
    ),
    (
        # Kişinin sözünde rol vardır, Mayen'inkinde yoktur; ikisi tabloda da birbirini tutar.
        f"""CREATE TABLE utterances (
            seq INTEGER PRIMARY KEY,
            id TEXT NOT NULL UNIQUE,
            time TEXT NOT NULL,
            session TEXT NOT NULL,
            turn_id TEXT,
            party TEXT NOT NULL {check_in("party", Party)},
            role TEXT {check_in("role", Role)},
            person_id TEXT,
            text TEXT NOT NULL,
            interrupted INTEGER NOT NULL CHECK (interrupted IN (0, 1)),
            CHECK ((party = '{Party.PERSON.value}') = (role IS NOT NULL))
        ) STRICT""",
        "CREATE INDEX utterances_time ON utterances (time, seq)",
        "CREATE INDEX utterances_session ON utterances (session, time, seq)",
        "CREATE INDEX utterances_turn ON utterances (turn_id, time, seq)",
    ),
    rebuild_events(),  # tool.requested
    rebuild_events(),  # state.changed
    (
        # Kişi başına tek iz; kişi silinince izi de gider. Vektör float32, little-endian.
        """CREATE TABLE voiceprints (
            person_id INTEGER PRIMARY KEY REFERENCES people (id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            vector BLOB NOT NULL CHECK (length(vector) > 0 AND length(vector) % 4 = 0)
        ) STRICT""",
    ),
    rebuild_events(),  # status unsupported
    ("ALTER TABLE people ADD COLUMN location TEXT",),
    rebuild_events(),  # fault
    rebuild_events(),  # record.forgotten
    rebuild_events(),  # record.deleted
    rebuild_events(),  # emergency.stop, proactive.resumed
    (
        # Proaktif davranışın kapalı kalma durumu (§10.7): tek satır.
        """CREATE TABLE proactive (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            paused INTEGER NOT NULL CHECK (paused IN (0, 1))
        ) STRICT""",
    ),
    rebuild_events(),  # dnd.changed
    rebuild_timers(),  # deferred
    (
        # Kalıcı DND pencereleri (§12): elle ya da süreli açılan aralıklar.
        """CREATE TABLE dnd_windows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            starts_at TEXT NOT NULL,
            ends_at TEXT,
            label TEXT NOT NULL DEFAULT ''
        ) STRICT""",
    ),
    rebuild_events(),  # memory.updated
    (
        # Kalıcı hafıza (§11.2, §11.3): olgular, dönem özetleri, kaynak bağları ve tek
        # ilerleme işareti.
        f"""CREATE TABLE facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            person_id TEXT,
            speaker TEXT NOT NULL,
            sensitivity TEXT NOT NULL {check_in("sensitivity", Sensitivity)},
            created_at TEXT NOT NULL
        ) STRICT""",
        """CREATE TABLE fact_sources (
            fact_id INTEGER NOT NULL REFERENCES facts (id) ON DELETE CASCADE,
            record_id TEXT NOT NULL,
            PRIMARY KEY (fact_id, record_id)
        ) STRICT""",
        "CREATE INDEX fact_sources_record ON fact_sources (record_id)",
        """CREATE TABLE summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            since TEXT NOT NULL,
            until TEXT NOT NULL,
            created_at TEXT NOT NULL
        ) STRICT""",
        """CREATE TABLE summary_sources (
            summary_id INTEGER NOT NULL REFERENCES summaries (id) ON DELETE CASCADE,
            record_id TEXT NOT NULL,
            PRIMARY KEY (summary_id, record_id)
        ) STRICT""",
        "CREATE INDEX summary_sources_record ON summary_sources (record_id)",
        """CREATE TABLE memory_cursor (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_seq INTEGER NOT NULL CHECK (last_seq >= 0)
        ) STRICT""",
    ),
    rebuild_events(),  # presence.interacted, reflex.fired, reflex.silent
    (
        # Refleks motoru (§12): kurallar ve kalıcı tekrar engelleme kayıtları.
        f"""CREATE TABLE reflexes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            kind TEXT NOT NULL {check_in("kind", ReflexKind)},
            status TEXT NOT NULL {check_in("status", ReflexStatus)},
            event_kind TEXT NOT NULL,
            match_json TEXT NOT NULL,
            time_span TEXT,
            dedup TEXT NOT NULL {check_in("dedup", DedupMode)},
            cooldown_s REAL NOT NULL CHECK (cooldown_s >= 0),
            respect_dnd INTEGER NOT NULL CHECK (respect_dnd IN (0, 1)),
            priority TEXT NOT NULL {check_in("priority", Priority)},
            action_json TEXT,
            prompt TEXT NOT NULL DEFAULT '',
            person_id TEXT,
            sensitivity TEXT NOT NULL {check_in("sensitivity", Sensitivity)}
        ) STRICT""",
        """CREATE TABLE reflex_runs (
            reflex_id TEXT NOT NULL,
            dedup_key TEXT NOT NULL,
            last_run_at TEXT NOT NULL,
            PRIMARY KEY (reflex_id, dedup_key)
        ) STRICT""",
    ),
)


def _own(path: Path) -> IO[str]:
    """Dosyanın tek sahibi olunduğunu kilitle zorlar (§3): ikinci süreç açamaz."""
    lock_path = path.with_name(f"{path.name}.lock")
    handle = lock_path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise StorageError(f"database is open in another process: {path}") from None
    return handle


class Database:
    """Sahibi olunan SQLite dosyası; açılışta bekleyen migration'lar uygulanır."""

    def __init__(self, path: Path, migrations: Sequence[Sequence[str]] = MIGRATIONS) -> None:
        self.path = path
        self._lock = threading.Lock()
        # Kilit bağlantıdan sonra: yanlış yolun hatası kilit dosyasının hatası gibi görünmesin.
        self._conn = sqlite3.connect(path, autocommit=True, check_same_thread=False)
        try:
            self._owner = _own(path)
        except StorageError:
            self._conn.close()
            raise
        try:
            self._configure()
            self.migrate(migrations)
            self._check_vocabularies(require_all=migrations is MIGRATIONS)
        except BaseException:
            self.close()
            raise

    def _configure(self) -> None:
        mode = str(self._conn.execute("PRAGMA journal_mode = WAL").fetchone()[0])
        if mode.lower() != "wal":
            # Ağ dosya sistemlerinde WAL sessizce reddedilir.
            raise StorageError(f"could not enable WAL, journal mode is {mode!r}: {self.path}")
        self._conn.execute("PRAGMA foreign_keys = ON")
        # Silinen satırın baytları dosyada kalmaz, üstüne sıfır yazılır (§11.4: sil gerçekten
        # siler). Kapalıyken silinen metin, boş sayfalarda okunabilir durur.
        self._conn.execute("PRAGMA secure_delete = ON")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Tek bir işlem; hata olursa geri alınır ve yükselir. Okumalar da buradan geçer."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def checkpoint(self) -> None:
        """WAL'ı ana dosyaya işler ve boşaltır: silinen bir satırın eski sayfaları WAL'da
        durmaya devam ederdi (§11.4)."""
        with self._lock:
            busy, _, _ = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            raise StorageError("WAL checkpoint could not finish: the database is busy")

    def version(self) -> int:
        with self.transaction() as conn:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self, migrations: Sequence[Sequence[str]]) -> None:
        """Bekleyen migration'lar sırayla; her biri sürüm damgasıyla aynı transaction'da."""
        current = self.version()
        if current > len(migrations):
            # Eski kodun yeni şemayı tanıdığını varsaymak sessiz bozulmanın en kısa yolu.
            raise StorageError(
                f"database version {current} is newer than the code ({len(migrations)})"
            )
        for number, statements in enumerate(migrations[current:], start=current + 1):
            try:
                with self.transaction() as conn:
                    for statement in statements:
                        conn.execute(statement)
                    # PRAGMA bağlama kabul etmez; değer koddaki sıradan gelir.
                    conn.execute(f"PRAGMA user_version = {number}")
            except sqlite3.Error as e:
                raise StorageError(f"migration {number} failed: {e}") from e

    def _check_vocabularies(self, *, require_all: bool = True) -> None:
        with self.transaction() as conn:
            for table, column, vocabulary in VOCABULARIES:
                row = conn.execute(
                    "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,)
                ).fetchone()
                if row is None and not require_all:
                    continue
                if row is None or check_in(column, vocabulary) not in row[0]:
                    raise StorageError(
                        f"{table}.{column} constraint differs from {vocabulary.__name__}; "
                        "a migration must rebuild it"
                    )

    def close(self) -> None:
        self._conn.close()
        # Kilit bağlantıdan sonra bırakılır; tersinde kapanan dosyayı başkası açabilirdi.
        self._owner.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class SqliteEventLog:
    """Olay kaydı (§11) SQLite'ta."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def append(self, event: Event) -> None:
        h = event.header
        body = json.dumps(event.body, ensure_ascii=False, allow_nan=False)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO events (id, kind, source, time, session, turn_id, duration_s,"
                " status, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(h.id),
                    h.kind.value,
                    h.source,
                    stamp(h.time),
                    h.session,
                    None if h.turn_id is None else str(h.turn_id),
                    h.duration_s,
                    None if h.status is None else h.status.value,
                    body,
                ),
            )
            conn.executemany(
                "INSERT INTO event_related (event_seq, record_id) VALUES (?, ?)",
                [(cursor.lastrowid, record) for record in dict.fromkeys(h.related)],
            )

    def read(
        self,
        *,
        session: str | None = None,
        turn_id: TurnId | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[Event]:
        condition, params = _range(session, turn_id, since, until)
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT seq, id, kind, source, time, session, turn_id, duration_s, status, body"
                f" FROM events {condition} ORDER BY time, seq",
                params,
            ).fetchall()
            related: dict[int, list[str]] = {}
            for seq, record in conn.execute(
                "SELECT event_seq, record_id FROM event_related"
                f" WHERE event_seq IN (SELECT seq FROM events {condition})"
                " ORDER BY rowid",
                params,
            ):
                related.setdefault(seq, []).append(record)
        return [_event(row, related.get(row[0], [])) for row in rows]

    def related_of(self, kind: EventKind) -> list[str]:
        """Bu türdeki olayların bağlı olduğu kayıtlar, zaman sırasıyla (unut, §11.4)."""
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT r.record_id FROM event_related r JOIN events e ON e.seq = r.event_seq"
                " WHERE e.kind = ? ORDER BY e.time, e.seq, r.rowid",
                (kind.value,),
            ).fetchall()
        return [str(row[0]) for row in rows]


# Unut ve sil kararlarının olayları silinmez: yalnızca kimlik taşırlar ve mezar taşının
# veritabanındaki karşılığıdırlar.
_DECISIONS = (EventKind.RECORD_FORGOTTEN.value, EventKind.RECORD_DELETED.value)


class SqliteRecordEraser:
    """Sil (§11.4): sözleri ve olay kaydındaki kopyalarını tek işlemde siler.

    Turun bütün olayları gider: tool argümanı ve sonucu içerik taşır, tek başına tool'un adı
    bile neyin sorulduğunu söyler. Kimlik listeleri JSON dizisi olarak geçer; SQLite'ın
    parametre sınırına takılmaz.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    def erase(self, turns: Sequence[TurnId], utterances: Sequence[UtteranceId]) -> Erased:
        turn_ids = json.dumps([str(t) for t in turns])
        with self._db.transaction() as conn:
            ids = [str(u) for u in utterances] + [
                str(row[0])
                for row in conn.execute(
                    "SELECT id FROM utterances"
                    " WHERE turn_id IN (SELECT value FROM json_each(?))",
                    (turn_ids,),
                )
            ]
            refs = json.dumps([f"utterance:{i}" for i in ids])
            recordings = tuple(
                str(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT b.record_id FROM event_related a"
                    " JOIN event_related b ON b.event_seq = a.event_seq"
                    " WHERE a.record_id IN (SELECT value FROM json_each(?))"
                    " AND b.record_id LIKE 'recording:%'",
                    (refs,),
                )
            )
            decisions = ", ".join(f"'{k}'" for k in _DECISIONS)
            events = conn.execute(
                "DELETE FROM events WHERE kind NOT IN (" + decisions + ") AND ("
                " turn_id IN (SELECT value FROM json_each(?))"
                " OR seq IN (SELECT event_seq FROM event_related"
                "  WHERE record_id IN (SELECT value FROM json_each(?))))",
                (turn_ids, refs),
            ).rowcount
            said = conn.execute(
                "DELETE FROM utterances WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            ).rowcount
            # Kaynak tur veya söz silindiğinde ondan türeyen olgu ve özetler de gider (§11.4).
            source_refs = json.dumps(
                [f"turn:{t}" for t in turns] + [f"utterance:{i}" for i in ids]
            )
            conn.execute(
                "DELETE FROM facts WHERE id IN ("
                " SELECT fact_id FROM fact_sources"
                " WHERE record_id IN (SELECT value FROM json_each(?)))",
                (source_refs,),
            )
            conn.execute(
                "DELETE FROM summaries WHERE id IN ("
                " SELECT summary_id FROM summary_sources"
                " WHERE record_id IN (SELECT value FROM json_each(?)))",
                (source_refs,),
            )
        self._db.checkpoint()
        return Erased(said, events, recordings)


def _event(row: tuple[Any, ...], related: list[str]) -> Event:
    # STRICT tablo sütun tiplerini zorlar; satır burada dataclass'a çevrilir ve yukarı çıkmaz.
    _, id_, kind, source, time, session, turn_id, duration_s, status, body = row
    header = Header(
        id=EventId(UUID(id_)),
        kind=EventKind(kind),
        source=source,
        time=parse_stamp(time),
        session=session,
        turn_id=None if turn_id is None else TurnId(UUID(turn_id)),
        duration_s=duration_s,
        status=None if status is None else Status(status),
        related=tuple(related),
    )
    return Event(header, json.loads(body))


def _range(
    session: str | None,
    turn_id: TurnId | None,
    since: datetime | None,
    until: datetime | None,
) -> tuple[str, list[str]]:
    """Olay kaydının ve transkriptin ortak süzgeci: oturum, tur ve `[since, until)`."""
    where: list[str] = []
    params: list[str] = []
    if session is not None:
        where.append("session = ?")
        params.append(session)
    if turn_id is not None:
        where.append("turn_id = ?")
        params.append(str(turn_id))
    if since is not None:
        where.append("time >= ?")
        params.append(stamp(since))
    if until is not None:
        where.append("time < ?")
        params.append(stamp(until))
    return (f"WHERE {' AND '.join(where)}" if where else ""), params


class SqliteTranscript:
    """Transkript (§11) SQLite'ta."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def append(self, utterance: Utterance) -> None:
        u = utterance
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO utterances (id, time, session, turn_id, party, role, person_id,"
                " text, interrupted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(u.id),
                    stamp(u.time),
                    u.session,
                    None if u.turn_id is None else str(u.turn_id),
                    u.party.value,
                    None if u.role is None else u.role.value,
                    u.person_id,
                    u.text,
                    int(u.interrupted),
                ),
            )

    def read(
        self,
        *,
        session: str | None = None,
        turn_id: TurnId | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[Utterance]:
        condition, params = _range(session, turn_id, since, until)
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, time, session, turn_id, party, role, person_id, text, interrupted"
                f" FROM utterances {condition} ORDER BY time, seq",
                params,
            ).fetchall()
        return [_utterance(row) for row in rows]

    def read_after(self, seq: int, limit: int) -> list[tuple[int, Utterance]]:
        """`seq` sonrası en çok `limit` söz, eklenme sırasıyla (§11.3)."""
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT seq, id, time, session, turn_id, party, role, person_id, text,"
                " interrupted FROM utterances WHERE seq > ? ORDER BY seq LIMIT ?",
                (seq, limit),
            ).fetchall()
        return [(int(row[0]), _utterance(row[1:])) for row in rows]


def _utterance(row: tuple[Any, ...]) -> Utterance:
    id_, time, session, turn_id, party, role, person_id, text, interrupted = row
    return Utterance(
        id=UtteranceId(UUID(id_)),
        time=parse_stamp(time),
        session=session,
        turn_id=None if turn_id is None else TurnId(UUID(turn_id)),
        party=Party(party),
        role=None if role is None else Role(role),
        person_id=person_id,
        text=text,
        interrupted=bool(interrupted),
    )


def _fold(text: str) -> str:
    # "İ".casefold() "i" + birleşen nokta verir; nokta atılmazsa "DİŞÇİ" "dişçi"yi bulamaz.
    return text.casefold().replace("\u0307", "")


class SqliteNoteStore:
    """Not deposu (§11). Arama Python'da: SQLite'ın `LIKE`'ı yalnızca ASCII harfleri katlar."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, text: str, sensitivity: Sensitivity) -> Note:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO notes (text, sensitivity) VALUES (?, ?)", (text, sensitivity.value)
            )
        return Note(str(cursor.lastrowid), text, sensitivity)

    def search(self, query: str) -> list[Note]:
        needle = _fold(query)
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, text, sensitivity FROM notes ORDER BY id"
            ).fetchall()
        return [
            Note(str(id_), text, Sensitivity(sensitivity))
            for id_, text, sensitivity in rows
            if needle in _fold(text)
        ]

    def delete(self, note_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM notes WHERE id = ?", (_number(note_id),))
        return cursor.rowcount > 0


def _number(record_id: str) -> int | None:
    # Numara olmayan bir kimlik hiçbir kayda denk gelmez; hata değil, "yok"tur.
    return int(record_id) if record_id.isdecimal() else None


_TIMER_COLUMNS = "id, due, text, priority, tolerance_s, sensitivity, person_id, state"


class SqliteTimerStore:
    """İş ve zamanlayıcı deposu (§11, §12)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add(
        self,
        due: datetime,
        text: str,
        priority: Priority,
        tolerance_s: float,
        sensitivity: Sensitivity,
        person_id: str | None,
    ) -> Timer:
        with self._db.transaction() as conn:
            row = conn.execute(
                "INSERT INTO timers (due, text, priority, tolerance_s, sensitivity, person_id,"
                f" state) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING {_TIMER_COLUMNS}",
                (
                    stamp(due),
                    text,
                    priority.value,
                    tolerance_s,
                    sensitivity.value,
                    person_id,
                    TimerState.PENDING.value,
                ),
            ).fetchone()
        return _timer(row)

    def get(self, timer_id: str) -> Timer | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                f"SELECT {_TIMER_COLUMNS} FROM timers WHERE id = ?", (_number(timer_id),)
            ).fetchone()
        return None if row is None else _timer(row)

    def _by_state(self, state: TimerState) -> list[Timer]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                f"SELECT {_TIMER_COLUMNS} FROM timers WHERE state = ? ORDER BY due, id",
                (state.value,),
            ).fetchall()
        return [_timer(row) for row in rows]

    def pending(self) -> list[Timer]:
        return self._by_state(TimerState.PENDING)

    def deferred(self) -> list[Timer]:
        return self._by_state(TimerState.DEFERRED)

    def defer(self, timer_id: str) -> None:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE timers SET state = ? WHERE id = ? AND state = ?",
                (TimerState.DEFERRED.value, _number(timer_id), TimerState.PENDING.value),
            )
            if cursor.rowcount == 0:
                raise StorageError(f"timer {timer_id} is not pending")

    def delete(self, timer_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM timers WHERE id = ? AND state = ?",
                (_number(timer_id), TimerState.PENDING.value),
            )
        return cursor.rowcount > 0

    def close(self, timer_id: str, state: TimerState) -> None:
        if state in (TimerState.PENDING, TimerState.DEFERRED):
            raise ValueError("a timer is closed with its outcome, not kept open")
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE timers SET state = ? WHERE id = ? AND state IN (?, ?)",
                (
                    state.value,
                    _number(timer_id),
                    TimerState.PENDING.value,
                    TimerState.DEFERRED.value,
                ),
            )
            if cursor.rowcount == 0:
                # İki kez kapatmak, aynı hatırlatmanın iki kez çaldığı demektir.
                raise StorageError(f"timer {timer_id} is not pending or deferred")


def _timer(row: tuple[Any, ...]) -> Timer:
    id_, due, text, priority, tolerance_s, sensitivity, person_id, state = row
    return Timer(
        id=str(id_),
        due=parse_stamp(due),
        text=text,
        priority=Priority(priority),
        tolerance_s=tolerance_s,
        sensitivity=Sensitivity(sensitivity),
        person_id=person_id,
        state=TimerState(state),
    )


class SqlitePersonStore:
    """Kişi profili deposu (§11.1)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def create_owner(
        self, name: str, language: str, address_as: str | None, devices: tuple[DeviceId, ...]
    ) -> Person:
        try:
            with self._db.transaction() as conn:
                cursor = conn.execute(
                    "INSERT INTO people (name, role, language, address_as) VALUES (?, ?, ?, ?)",
                    (name, Role.OWNER.value, language, address_as),
                )
                conn.executemany(
                    "INSERT INTO devices (id, person_id) VALUES (?, ?)",
                    [(device, cursor.lastrowid) for device in dict.fromkeys(devices)],
                )
        except sqlite3.IntegrityError as e:
            # SQLite kısıtı adıyla değil sütunuyla bildirir.
            if "people.role" in str(e):
                raise OwnerExistsError("an owner is already set up") from e
            if "devices.id" in str(e):
                raise DevicePairedError("a device is already paired to someone") from e
            raise
        return Person(
            str(cursor.lastrowid),
            name,
            Role.OWNER,
            language,
            address_as,
            tuple(dict.fromkeys(devices)),
        )

    def owner(self) -> Person | None:
        return self._one("role = ?", Role.OWNER.value)

    def get(self, person_id: str) -> Person | None:
        number = _number(person_id)
        return None if number is None else self._one("id = ?", number)

    def by_device(self, device: DeviceId) -> Person | None:
        return self._one("id = (SELECT person_id FROM devices WHERE id = ?)", device)

    def _one(self, condition: str, value: str | int) -> Person | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id, name, role, language, address_as, location FROM people"
                f" WHERE {condition}",
                (value,),
            ).fetchone()
            if row is None:
                return None
            devices = conn.execute(
                "SELECT id FROM devices WHERE person_id = ? ORDER BY id", (row[0],)
            ).fetchall()
        id_, name, role, language, address_as, location = row
        return Person(
            str(id_),
            name,
            Role(role),
            language,
            address_as,
            tuple(DeviceId(d) for (d,) in devices),
            location,
        )

    def set_location(self, person_id: str, location: str | None) -> None:
        number = _number(person_id)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE people SET location = ? WHERE id = ?", (location, number)
            )
        if number is None or cursor.rowcount == 0:
            raise KeyError(person_id)

    def pair_device(self, person_id: str, device: DeviceId) -> bool:
        if not device.strip():
            raise ValueError("device id cannot be empty")
        number = _number(person_id)
        with self._db.transaction() as conn:
            if (
                number is None
                or conn.execute("SELECT 1 FROM people WHERE id = ?", (number,)).fetchone()
                is None
            ):
                raise KeyError(person_id)
            existing = conn.execute(
                "SELECT person_id FROM devices WHERE id = ?", (device,)
            ).fetchone()
            if existing is not None:
                if existing[0] == number:
                    return False
                raise DevicePairedError("a device is already paired to someone else")
            conn.execute("INSERT INTO devices (id, person_id) VALUES (?, ?)", (device, number))
        return True

    def unpair_device(self, person_id: str, device: DeviceId) -> bool:
        number = _number(person_id)
        with self._db.transaction() as conn:
            if (
                number is None
                or conn.execute("SELECT 1 FROM people WHERE id = ?", (number,)).fetchone()
                is None
            ):
                raise KeyError(person_id)
            cursor = conn.execute(
                "DELETE FROM devices WHERE id = ? AND person_id = ?", (device, number)
            )
        return cursor.rowcount > 0


class SqliteVoiceprintStore:
    """Ses izleri (§10.4); profilden ayrı tablo, modele giden hiçbir sorguya girmez (§11.1)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def set(self, person_id: str, model: str, vector: tuple[float, ...]) -> None:
        number = _number(person_id)
        blob = struct.pack(f"<{len(vector)}f", *vector)
        with self._db.transaction() as conn:
            if (
                number is None
                or conn.execute("SELECT 1 FROM people WHERE id = ?", (number,)).fetchone()
                is None
            ):
                raise KeyError(person_id)
            conn.execute(
                "INSERT INTO voiceprints (person_id, model, vector) VALUES (?, ?, ?)"
                " ON CONFLICT (person_id) DO UPDATE SET model = excluded.model,"
                " vector = excluded.vector",
                (number, model, blob),
            )

    def all(self) -> list[Voiceprint]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT person_id, model, vector FROM voiceprints ORDER BY person_id"
            ).fetchall()
        return [
            Voiceprint(str(person_id), model, struct.unpack(f"<{len(blob) // 4}f", blob))
            for person_id, model, blob in rows
        ]


class SqliteProactiveStore:
    """Proaktif davranışın kapalı kalma durumu (§10.7): yeniden başlatmada korunur."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def is_paused(self) -> bool:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT paused FROM proactive WHERE id = 1").fetchone()
        return bool(row[0]) if row is not None else False

    def set_paused(self, paused: bool) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO proactive (id, paused) VALUES (1, ?)"
                " ON CONFLICT (id) DO UPDATE SET paused = excluded.paused",
                (int(paused),),
            )


class SqliteDndStore:
    """Kalıcı rahatsız etme (DND) pencereleri (§12)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, starts_at: datetime, ends_at: datetime | None, label: str = "") -> DndWindow:
        end_text = None if ends_at is None else stamp(ends_at)
        with self._db.transaction() as conn:
            row = conn.execute(
                "INSERT INTO dnd_windows (starts_at, ends_at, label) VALUES (?, ?, ?)"
                " RETURNING id, starts_at, ends_at, label",
                (stamp(starts_at), end_text, label),
            ).fetchone()
        return _dnd_window(row)

    def windows(self) -> list[DndWindow]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, starts_at, ends_at, label FROM dnd_windows ORDER BY starts_at, id"
            ).fetchall()
        return [_dnd_window(row) for row in rows]

    def clear_active(self, now: datetime) -> int:
        now_text = stamp(now)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM dnd_windows"
                " WHERE starts_at <= ? AND (ends_at IS NULL OR ends_at > ?)",
                (now_text, now_text),
            )
        return cursor.rowcount


def _dnd_window(row: tuple[Any, ...]) -> DndWindow:
    id_, starts_at, ends_at, label = row
    return DndWindow(
        id=str(id_),
        starts_at=parse_stamp(starts_at),
        ends_at=None if ends_at is None else parse_stamp(ends_at),
        label=label,
    )


class SqliteMemoryStore:
    """Kalıcı hafıza deposu (§11.2, §11.3): olgular, özetler ve tek ilerleme işareti."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def cursor(self) -> int:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT last_seq FROM memory_cursor WHERE id = 1").fetchone()
        return int(row[0]) if row is not None else 0

    def list_facts(self, *, query: str = "", limit: int | None = None) -> list[Fact]:
        needle = _fold(query.strip())
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, text, person_id, speaker, sensitivity, created_at"
                " FROM facts ORDER BY created_at DESC, id DESC"
            ).fetchall()
            sources: dict[int, list[str]] = {}
            for fact_id, record_id in conn.execute(
                "SELECT fact_id, record_id FROM fact_sources ORDER BY fact_id, record_id"
            ):
                sources.setdefault(int(fact_id), []).append(str(record_id))
        facts: list[Fact] = []
        for row in rows:
            fact = _fact(row, sources.get(int(row[0]), ()))
            if needle and needle not in _fold(fact.text) and needle not in _fold(fact.speaker):
                continue
            facts.append(fact)
            if limit is not None and len(facts) >= limit:
                break
        return facts

    def delete_fact(self, fact_id: str) -> bool:
        if not fact_id.isdigit():
            return False
        with self._db.transaction() as conn:
            deleted = conn.execute("DELETE FROM facts WHERE id = ?", (int(fact_id),)).rowcount
        return deleted > 0

    def list_summaries(self, *, limit: int | None = None) -> list[Summary]:
        with self._db.transaction() as conn:
            if limit is None:
                rows = conn.execute(
                    "SELECT id, text, since, until, created_at"
                    " FROM summaries ORDER BY until DESC, id DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, text, since, until, created_at"
                    " FROM summaries ORDER BY until DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            sources: dict[int, list[str]] = {}
            for summary_id, record_id in conn.execute(
                "SELECT summary_id, record_id FROM summary_sources"
                " ORDER BY summary_id, record_id"
            ):
                sources.setdefault(int(summary_id), []).append(str(record_id))
        return [_summary(row, sources.get(int(row[0]), ())) for row in rows]

    def commit_batch(
        self,
        *,
        new_cursor: int,
        summary: NewSummary | None,
        new_facts: Sequence[NewFact],
        replace_ids: Sequence[str],
    ) -> list[Fact]:
        added: list[Fact] = []
        with self._db.transaction() as conn:
            for old_id in replace_ids:
                if old_id.isdigit():
                    conn.execute("DELETE FROM facts WHERE id = ?", (int(old_id),))
            for item in new_facts:
                row = conn.execute(
                    "INSERT INTO facts (text, person_id, speaker, sensitivity, created_at)"
                    " VALUES (?, ?, ?, ?, ?)"
                    " RETURNING id, text, person_id, speaker, sensitivity, created_at",
                    (
                        item.text,
                        item.person_id,
                        item.speaker,
                        item.sensitivity.value,
                        stamp(item.created_at),
                    ),
                ).fetchone()
                fid = int(row[0])
                unique_sources = tuple(dict.fromkeys(item.sources))
                for record_id in unique_sources:
                    conn.execute(
                        "INSERT INTO fact_sources (fact_id, record_id) VALUES (?, ?)",
                        (fid, record_id),
                    )
                added.append(_fact(row, unique_sources))
            if summary is not None:
                srow = conn.execute(
                    "INSERT INTO summaries (text, since, until, created_at)"
                    " VALUES (?, ?, ?, ?) RETURNING id",
                    (
                        summary.text,
                        stamp(summary.since),
                        stamp(summary.until),
                        stamp(summary.created_at),
                    ),
                ).fetchone()
                sid = int(srow[0])
                for record_id in dict.fromkeys(summary.sources):
                    conn.execute(
                        "INSERT INTO summary_sources (summary_id, record_id) VALUES (?, ?)",
                        (sid, record_id),
                    )
            conn.execute(
                "INSERT INTO memory_cursor (id, last_seq) VALUES (1, ?)"
                " ON CONFLICT (id) DO UPDATE SET last_seq = MAX(last_seq, excluded.last_seq)",
                (new_cursor,),
            )
        return added


def _fact(row: tuple[Any, ...], sources: Sequence[str]) -> Fact:
    id_, text, person_id, speaker, sensitivity, created_at = row
    return Fact(
        id=str(id_),
        text=text,
        person_id=person_id,
        speaker=speaker,
        sensitivity=Sensitivity(sensitivity),
        created_at=parse_stamp(created_at),
        sources=tuple(sources),
    )


def _summary(row: tuple[Any, ...], sources: Sequence[str]) -> Summary:
    id_, text, since, until, created_at = row
    return Summary(
        id=str(id_),
        text=text,
        since=parse_stamp(since),
        until=parse_stamp(until),
        created_at=parse_stamp(created_at),
        sources=tuple(sources),
    )


class SqliteReflexStore:
    """Refleks kuralları ve tekrar engelleme kayıtları (§12)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, reflex: NewReflex) -> Reflex:
        action_json = (
            None
            if reflex.action is None
            else json.dumps(
                {"tool": reflex.action.tool, "arguments": dict(reflex.action.arguments)},
                ensure_ascii=False,
            )
        )
        with self._db.transaction() as conn:
            row = conn.execute(
                "INSERT INTO reflexes (name, kind, status, event_kind, match_json, time_span,"
                " dedup, cooldown_s, respect_dnd, priority, action_json, prompt, person_id,"
                " sensitivity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " RETURNING id, name, kind, status, event_kind, match_json, time_span, dedup,"
                " cooldown_s, respect_dnd, priority, action_json, prompt, person_id,"
                " sensitivity",
                (
                    reflex.name,
                    reflex.kind.value,
                    reflex.status.value,
                    reflex.event_kind.value,
                    json.dumps(dict(reflex.match), ensure_ascii=False),
                    reflex.time_span,
                    reflex.dedup.value,
                    reflex.cooldown_s,
                    int(reflex.respect_dnd),
                    reflex.priority.value,
                    action_json,
                    reflex.prompt,
                    reflex.person_id,
                    reflex.sensitivity.value,
                ),
            ).fetchone()
        return _reflex(row)

    def list(self) -> list[Reflex]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, name, kind, status, event_kind, match_json, time_span, dedup,"
                " cooldown_s, respect_dnd, priority, action_json, prompt, person_id,"
                " sensitivity FROM reflexes ORDER BY id"
            ).fetchall()
        return [_reflex(row) for row in rows]

    def get(self, reflex_id: str) -> Reflex | None:
        if not reflex_id.isdigit():
            return None
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id, name, kind, status, event_kind, match_json, time_span, dedup,"
                " cooldown_s, respect_dnd, priority, action_json, prompt, person_id,"
                " sensitivity FROM reflexes WHERE id = ?",
                (int(reflex_id),),
            ).fetchone()
        return None if row is None else _reflex(row)

    def set_status(self, reflex_id: str, status: ReflexStatus) -> bool:
        if not reflex_id.isdigit():
            return False
        with self._db.transaction() as conn:
            changed = conn.execute(
                "UPDATE reflexes SET status = ? WHERE id = ?",
                (status.value, int(reflex_id)),
            ).rowcount
        return changed > 0

    def delete(self, reflex_id: str) -> bool:
        if not reflex_id.isdigit():
            return False
        with self._db.transaction() as conn:
            deleted = conn.execute(
                "DELETE FROM reflexes WHERE id = ?", (int(reflex_id),)
            ).rowcount
            if deleted:
                conn.execute("DELETE FROM reflex_runs WHERE reflex_id = ?", (reflex_id,))
        return deleted > 0

    def last_run(self, reflex_id: str, dedup_key: str) -> datetime | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT last_run_at FROM reflex_runs WHERE reflex_id = ? AND dedup_key = ?",
                (reflex_id, dedup_key),
            ).fetchone()
        return None if row is None else parse_stamp(str(row[0]))

    def record_run(self, reflex_id: str, dedup_key: str, at: datetime) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO reflex_runs (reflex_id, dedup_key, last_run_at) VALUES (?, ?, ?)"
                " ON CONFLICT (reflex_id, dedup_key)"
                " DO UPDATE SET last_run_at = excluded.last_run_at",
                (reflex_id, dedup_key, stamp(at)),
            )


def _reflex(row: tuple[Any, ...]) -> Reflex:
    (
        id_,
        name,
        kind,
        status,
        event_kind,
        match_json,
        time_span,
        dedup,
        cooldown_s,
        respect_dnd,
        priority,
        action_json,
        prompt,
        person_id,
        sensitivity,
    ) = row
    action = None
    if action_json is not None:
        raw_action = json.loads(action_json)
        action = ReflexAction(
            tool=str(raw_action["tool"]),
            arguments=dict(raw_action.get("arguments", {})),
        )
    return Reflex(
        id=str(id_),
        name=str(name),
        kind=ReflexKind(kind),
        status=ReflexStatus(status),
        event_kind=EventKind(event_kind),
        match=json.loads(match_json),
        time_span=time_span,
        dedup=DedupMode(dedup),
        cooldown_s=float(cooldown_s),
        respect_dnd=bool(respect_dnd),
        priority=Priority(priority),
        action=action,
        prompt=str(prompt),
        person_id=person_id,
        sensitivity=Sensitivity(sensitivity),
        from_config=False,
    )
