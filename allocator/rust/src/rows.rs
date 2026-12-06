use rusqlite::{Connection, OptionalExtension, Row, params, types::ValueRef};
use serde_json::{Map, Value, json};

use crate::{LeasePhase, Rejected, tokens::hex};

pub(crate) fn sqlite_json(row: &Row<'_>) -> rusqlite::Result<Value> {
    let mut result = Map::new();
    let statement = row.as_ref();
    for column in 0..statement.column_count() {
        let name = statement.column_name(column)?;
        let value = match row.get_ref(column)? {
            ValueRef::Null => Value::Null,
            ValueRef::Integer(value) => json!(value),
            ValueRef::Real(value) => json!(value),
            ValueRef::Text(value) => {
                let value = std::str::from_utf8(value)
                    .map_err(|error| rusqlite::Error::Utf8Error(column, error))?;
                json!(value)
            }
            ValueRef::Blob(_) => {
                return Err(rusqlite::Error::InvalidColumnType(
                    column,
                    name.into(),
                    rusqlite::types::Type::Blob,
                ));
            }
        };
        result.insert(name.into(), value);
    }
    Ok(Value::Object(result))
}

pub(crate) fn stored(value: &Value) -> Result<Value, Rejected> {
    if value.is_null() {
        return Ok(Value::Null);
    }
    let raw = value.as_str().ok_or_else(invalid_data)?;
    serde_json::from_str(raw).map_err(|_| invalid_data())
}

pub(crate) fn text<'a>(row: &'a Value, key: &str) -> Result<&'a str, Rejected> {
    row[key].as_str().ok_or_else(invalid_data)
}

pub(crate) fn invalid_data() -> Rejected {
    Rejected::new(
        "ledger_reconciliation_required",
        "The lease ledger contains an invalid record.",
        409,
    )
}

pub(crate) fn no_lease() -> Rejected {
    Rejected::new("unknown_lease", "No lease has this identifier.", 404)
}

pub(crate) fn lease(db: &Connection, id: &str, owner: Option<&str>) -> Result<Value, Rejected> {
    if !hex(id, 32) {
        return Err(no_lease());
    }
    db.query_row(
        "SELECT * FROM lease WHERE id=? AND (? IS NULL OR owner=?)",
        params![id, owner, owner],
        sqlite_json,
    )
    .optional()?
    .ok_or_else(no_lease)
}

pub(crate) fn phase(row: &Value) -> Result<LeasePhase, Rejected> {
    serde_json::from_value(row["phase"].clone()).map_err(|_| invalid_data())
}
