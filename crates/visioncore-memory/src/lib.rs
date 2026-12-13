#![forbid(unsafe_code)]

use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::Serialize;
use serde_json::Value;
use std::path::Path;
use std::sync::Mutex;

const MAX_EVENT_QUERY: usize = 10_000;

#[derive(Debug)]
pub enum MemoryError {
    Sqlite(rusqlite::Error),
    Json(serde_json::Error),
    LockPoisoned,
    InvalidLimit,
    TimestampOutOfRange,
    SequenceOutOfRange,
}

impl std::fmt::Display for MemoryError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Sqlite(error) => write!(formatter, "metadata database error: {error}"),
            Self::Json(error) => write!(formatter, "metadata serialization error: {error}"),
            Self::LockPoisoned => write!(formatter, "metadata database lock was poisoned"),
            Self::InvalidLimit => write!(formatter, "event query limit is outside 1..=10000"),
            Self::TimestampOutOfRange => write!(formatter, "timestamp does not fit SQLite INTEGER"),
            Self::SequenceOutOfRange => write!(formatter, "event sequence exceeds u64"),
        }
    }
}

impl std::error::Error for MemoryError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Sqlite(error) => Some(error),
            Self::Json(error) => Some(error),
            _ => None,
        }
    }
}

impl From<rusqlite::Error> for MemoryError {
    fn from(error: rusqlite::Error) -> Self {
        Self::Sqlite(error)
    }
}

impl From<serde_json::Error> for MemoryError {
    fn from(error: serde_json::Error) -> Self {
        Self::Json(error)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct StoredObject {
    pub object_id: String,
    pub observed_at_ns: u128,
    pub payload: Value,
}

#[derive(Debug, Clone, PartialEq)]
pub struct StoredEvent {
    pub event_id: u64,
    pub sequence: u64,
    pub event_type: String,
    pub object_id: Option<String>,
    pub timestamp_ns: u128,
    pub payload: Value,
}

pub struct MetadataStore {
    connection: Mutex<Connection>,
}

impl MetadataStore {
    pub fn open(path: impl AsRef<Path>) -> Result<Self, MemoryError> {
        Self::from_connection(Connection::open(path)?)
    }

    pub fn open_in_memory() -> Result<Self, MemoryError> {
        Self::from_connection(Connection::open_in_memory()?)
    }

    fn from_connection(connection: Connection) -> Result<Self, MemoryError> {
        connection.execute_batch(
            "PRAGMA foreign_keys = ON;
             CREATE TABLE IF NOT EXISTS objects (
                 object_id TEXT PRIMARY KEY NOT NULL,
                 observed_at_ns INTEGER NOT NULL,
                 payload_json TEXT NOT NULL
             );
             CREATE TABLE IF NOT EXISTS events (
                 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                 event_type TEXT NOT NULL,
                 object_id TEXT,
                 timestamp_ns INTEGER NOT NULL,
                 payload_json TEXT NOT NULL
             );
             CREATE INDEX IF NOT EXISTS events_timestamp_idx ON events(timestamp_ns);
             CREATE TABLE IF NOT EXISTS metadata (
                 key TEXT PRIMARY KEY NOT NULL,
                 value INTEGER NOT NULL
             );
             INSERT OR IGNORE INTO metadata(key, value) VALUES ('next_object_id', 1);",
        )?;
        Ok(Self {
            connection: Mutex::new(connection),
        })
    }

    pub fn save_object<T: Serialize>(
        &self,
        object_id: &str,
        observed_at_ns: u128,
        object: &T,
    ) -> Result<(), MemoryError> {
        let timestamp = timestamp_to_sqlite(observed_at_ns)?;
        let payload = serde_json::to_string(object)?;
        self.connection
            .lock()
            .map_err(|_| MemoryError::LockPoisoned)?
            .execute(
                "INSERT INTO objects(object_id, observed_at_ns, payload_json)
                 VALUES (?1, ?2, ?3)
                 ON CONFLICT(object_id) DO UPDATE SET
                     observed_at_ns = excluded.observed_at_ns,
                     payload_json = excluded.payload_json",
                params![object_id, timestamp, payload],
            )?;
        Ok(())
    }

    pub fn load_object(&self, object_id: &str) -> Result<Option<StoredObject>, MemoryError> {
        let connection = self
            .connection
            .lock()
            .map_err(|_| MemoryError::LockPoisoned)?;
        connection
            .query_row(
                "SELECT object_id, observed_at_ns, payload_json FROM objects WHERE object_id = ?1",
                [object_id],
                |row| {
                    let timestamp: i64 = row.get(1)?;
                    let payload: String = row.get(2)?;
                    Ok((row.get::<_, String>(0)?, timestamp, payload))
                },
            )
            .optional()?
            .map(|(object_id, timestamp, payload)| {
                Ok(StoredObject {
                    object_id,
                    observed_at_ns: timestamp as u128,
                    payload: serde_json::from_str(&payload)?,
                })
            })
            .transpose()
    }

    pub fn list_objects(&self) -> Result<Vec<StoredObject>, MemoryError> {
        let connection = self
            .connection
            .lock()
            .map_err(|_| MemoryError::LockPoisoned)?;
        let mut statement = connection.prepare(
            "SELECT object_id, observed_at_ns, payload_json FROM objects ORDER BY object_id",
        )?;
        let rows = statement.query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, String>(2)?,
            ))
        })?;
        rows.map(|row| {
            let (object_id, timestamp, payload) = row?;
            Ok(StoredObject {
                object_id,
                observed_at_ns: timestamp as u128,
                payload: serde_json::from_str(&payload)?,
            })
        })
        .collect()
    }

    pub fn allocate_object_id(&self) -> Result<String, MemoryError> {
        let mut connection = self
            .connection
            .lock()
            .map_err(|_| MemoryError::LockPoisoned)?;
        let transaction =
            connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let next: i64 = transaction.query_row(
            "SELECT value FROM metadata WHERE key = 'next_object_id'",
            [],
            |row| row.get(0),
        )?;
        let following = next.checked_add(1).ok_or(MemoryError::SequenceOutOfRange)?;
        transaction.execute(
            "UPDATE metadata SET value = ?1 WHERE key = 'next_object_id'",
            [following],
        )?;
        transaction.commit()?;
        Ok(format!("obj_{next:012}"))
    }

    pub fn append_event(
        &self,
        event_type: &str,
        object_id: Option<&str>,
        timestamp_ns: u128,
        payload: &Value,
    ) -> Result<StoredEvent, MemoryError> {
        let timestamp = timestamp_to_sqlite(timestamp_ns)?;
        let payload_json = serde_json::to_string(payload)?;
        let mut connection = self
            .connection
            .lock()
            .map_err(|_| MemoryError::LockPoisoned)?;
        let transaction =
            connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        transaction.execute(
            "INSERT INTO events(event_type, object_id, timestamp_ns, payload_json)
             VALUES (?1, ?2, ?3, ?4)",
            params![event_type, object_id, timestamp, payload_json],
        )?;
        let sequence = transaction.last_insert_rowid();
        let event_id = u64::try_from(sequence).map_err(|_| MemoryError::SequenceOutOfRange)?;
        transaction.commit()?;
        Ok(StoredEvent {
            event_id,
            sequence: event_id,
            event_type: event_type.to_owned(),
            object_id: object_id.map(str::to_owned),
            timestamp_ns,
            payload: payload.clone(),
        })
    }

    pub fn events_after(
        &self,
        sequence: u64,
        limit: usize,
    ) -> Result<Vec<StoredEvent>, MemoryError> {
        if !(1..=MAX_EVENT_QUERY).contains(&limit) {
            return Err(MemoryError::InvalidLimit);
        }
        let sequence =
            i64::try_from(sequence).map_err(|_| MemoryError::SequenceOutOfRange)?;
        let connection = self
            .connection
            .lock()
            .map_err(|_| MemoryError::LockPoisoned)?;
        let mut statement = connection.prepare(
            "SELECT sequence, event_type, object_id, timestamp_ns, payload_json
             FROM events WHERE sequence > ?1 ORDER BY sequence LIMIT ?2",
        )?;
        let rows = statement.query_map(params![sequence, limit as i64], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, Option<String>>(2)?,
                row.get::<_, i64>(3)?,
                row.get::<_, String>(4)?,
            ))
        })?;
        rows.map(|row| {
            let (sequence, event_type, object_id, timestamp, payload) = row?;
            let event_id =
                u64::try_from(sequence).map_err(|_| MemoryError::SequenceOutOfRange)?;
            Ok(StoredEvent {
                event_id,
                sequence: event_id,
                event_type,
                object_id,
                timestamp_ns: timestamp as u128,
                payload: serde_json::from_str(&payload)?,
            })
        })
        .collect()
    }

    pub fn delete_events_before(&self, timestamp_ns: u128) -> Result<usize, MemoryError> {
        let timestamp = timestamp_to_sqlite(timestamp_ns)?;
        let removed = self
            .connection
            .lock()
            .map_err(|_| MemoryError::LockPoisoned)?
            .execute("DELETE FROM events WHERE timestamp_ns < ?1", [timestamp])?;
        Ok(removed)
    }
}

fn timestamp_to_sqlite(timestamp_ns: u128) -> Result<i64, MemoryError> {
    i64::try_from(timestamp_ns).map_err(|_| MemoryError::TimestampOutOfRange)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::fs;

    #[test]
    fn allocates_stable_ids_and_monotonic_event_sequences() {
        let store = MetadataStore::open_in_memory().unwrap();
        assert_eq!(store.allocate_object_id().unwrap(), "obj_000000000001");
        assert_eq!(store.allocate_object_id().unwrap(), "obj_000000000002");

        let first = store
            .append_event("object.new", Some("obj_000000000001"), 10, &json!({}))
            .unwrap();
        let second = store
            .append_event("object.changed", Some("obj_000000000001"), 11, &json!({}))
            .unwrap();
        assert_eq!((first.event_id, first.sequence), (1, 1));
        assert_eq!((second.event_id, second.sequence), (2, 2));
    }

    #[test]
    fn persists_metadata_across_store_reopen() {
        let directory = Path::new("target/p7-state-tests");
        fs::create_dir_all(directory).unwrap();
        let path = directory.join(format!("metadata-{}.sqlite3", std::process::id()));
        {
            let store = MetadataStore::open(&path).unwrap();
            store
                .save_object("obj_fixture", 123, &json!({"role": "button"}))
                .unwrap();
            store
                .append_event(
                    "object.new",
                    Some("obj_fixture"),
                    123,
                    &json!({"fixture": true}),
                )
                .unwrap();
        }

        let reopened = MetadataStore::open(&path).unwrap();
        assert_eq!(
            reopened.load_object("obj_fixture").unwrap().unwrap().payload,
            json!({"role": "button"})
        );
        assert_eq!(reopened.events_after(0, 10).unwrap().len(), 1);
        assert_eq!(reopened.allocate_object_id().unwrap(), "obj_000000000001");
    }

    #[test]
    fn event_history_is_bounded_and_can_be_retained_by_age() {
        let store = MetadataStore::open_in_memory().unwrap();
        for timestamp in [10, 20, 30] {
            store
                .append_event("object.changed", None, timestamp, &json!({}))
                .unwrap();
        }
        assert_eq!(store.events_after(0, 2).unwrap().len(), 2);
        assert_eq!(store.delete_events_before(20).unwrap(), 1);
        assert_eq!(store.events_after(0, 10).unwrap().len(), 2);
        assert!(matches!(
            store.events_after(0, MAX_EVENT_QUERY + 1),
            Err(MemoryError::InvalidLimit)
        ));
    }
}
