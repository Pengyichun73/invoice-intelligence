"""Framework-independent recursive JSON value types."""


type JsonValue = bool | int | float | str | None | list["JsonValue"] | dict[str, "JsonValue"]
