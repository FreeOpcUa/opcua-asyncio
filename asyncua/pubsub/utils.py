import datetime

from asyncua.ua import QualifiedName, UaError, VersionTime


def version_time_now() -> VersionTime:
    # Generates seconds since year 2000 see. Part4 7.38
    return VersionTime(
        (datetime.datetime.now(datetime.UTC) - datetime.datetime(2000, 1, 1, 0, 0, 0, 0, datetime.UTC)).total_seconds()
    )


def browse_name(name: str | None) -> QualifiedName:
    if name is None:
        raise UaError("A PubSub object needs a name to appear in the address space")
    return QualifiedName.from_string(name)
