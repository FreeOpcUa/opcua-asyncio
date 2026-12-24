# opcua-asyncio

[![Python package](https://github.com/FreeOpcUa/opcua-asyncio/workflows/Python%20package/badge.svg)](https://github.com/FreeOpcUa/opcua-asyncio/actions)
[![PyPI Package](https://badge.fury.io/py/asyncua.svg)](https://badge.fury.io/py/asyncua)

`asyncua` is an asyncio OPC UA (IEC 62541) client and server for Python >= 3.11 and pypy3.
A [synchronous wrapper](https://github.com/FreeOpcUa/opcua-asyncio/blob/master/asyncua/sync.py) with the same API
is included for code that does not use asyncio.

The API has two levels that can be mixed in one application: high level classes (`Client`, `Server`, `Node`,
`Subscription`) to write a client or a server in a few lines, and a low level interface to send and receive every
structure defined by the specification. Most low level code is generated from the XML specification.

The library is fully type annotated and checked with mypy in strict mode.
It comes with no warranty; bugs and API changes happen.

## Upgrading to 3.0

Version 3.0 breaks the API to make it statically typable: every method has one signature, methods that had several
modes are split, and conversions are explicit constructors such as `NodeId.from_string` or `Variant.from_python`.
See the [migration guide](https://github.com/FreeOpcUa/opcua-asyncio/blob/master/docs/usage/migration-3.0.rst).

## Installation

    uv pip install asyncua

## Usage

```python
import asyncio

from asyncua import Client, ua


async def main() -> None:
    async with Client(url="opc.tcp://localhost:4840/freeopcua/server/") as client:
        node = client.get_node(ua.NodeId.from_string("ns=2;i=2"))
        value = await node.read_value()
        await node.write_value(value + 1)


asyncio.run(main())
```

- Documentation: [ReadTheDocs](http://opcua-asyncio.readthedocs.org/en/latest/)
- [Examples](https://github.com/FreeOpcUa/opcua-asyncio/tree/master/examples); start with
  [client-minimal.py](https://github.com/FreeOpcUa/opcua-asyncio/blob/master/examples/client-minimal.py) and
  [server-minimal.py](https://github.com/FreeOpcUa/opcua-asyncio/blob/master/examples/server-minimal.py).
  Examples for the synchronous API are in `examples/sync`.
- GUI client: https://github.com/FreeOpcUa/opcua-client-gui

## Command line tools

Installed with the package:

- `uadiscover`: find servers and list endpoints
- `uals`: list the children of a node
- `uaread`, `uawrite`: read or write an attribute of a node
- `uacall`: call a method
- `uasubscribe`: subscribe to a node and print data changes or events
- `uahistoryread`: read the history of a node
- `uageneratestructs`: generate Python code for the custom structures of a server
- `uaclient`: connect to a server and start a Python shell
- `uaserver`: start a demo server, for example `uaserver --populate --certificate cert.pem --private_key pk.pem`

A certificate can be generated with
[generate_certificate.sh](https://github.com/FreeOpcUa/opcua-asyncio/tree/master/examples/generate_certificate.sh).

## Features

Client and server:

- binary protocol over TCP, with signing and encryption
- user name, certificate and anonymous authentication
- read, write, browse, path translation, method calls
- subscriptions to data changes and events
- node management (add and delete nodes and references)
- history of data changes and events
- custom structures and enumerations
- XML nodeset import and export
- PubSub over UDP (UADP)

Client only: automatic reconnection, redundancy with the HA client, reverse connect, file transfer.

Server only: address space generated from the specification, user managers and permission rules, certificate
validation, state machines.

Not implemented: WebSocket and HTTPS transports, the XML encoding, views, selection of localized texts by locale.

The interoperability of the client and the server is tested against open62541, async-opcua and the Prosys
simulation server in [interop-testing](https://github.com/FreeOpcUa/interop-testing).
For a ready-made zero-hardware test environment, [ProtoForge](https://github.com/suoten/ProtoForge) simulates OPC UA servers (among 39 industrial protocols: Modbus, Siemens S7, IEC 104, DNP3, ...) with realistic value generation and fault injection - useful for exercising OPC UA clients without physical devices.

Loading the standard address space is the slowest part of a server start. On small devices, pass a cache file to
`Server.init(shelf_file=...)`: it is written on the first start and loaded on the following ones.

## Development

OPC UA structures keep the CamelCase names of the specification. Line length is 120.

- `asyncua/ua`: UA structures and the binary protocol, mostly generated
- `asyncua/common`: high level objects shared by the client and the server
- `asyncua/client`, `asyncua/server`: client and server code
- `asyncua/crypto`: security policies and certificate handling
- `asyncua/pubsub`: PubSub
- `asyncua/sync.py`: synchronous wrapper
- `asyncua/tools.py`: command line tools
- `schemas`: specification files and the scripts that generate code from them
- `tests`, `examples`, `docs`

UADP currently supports only unsecured publishing. Configurations requesting `Sign` or
`SignAndEncrypt` are rejected at connection start; unset (`Invalid`) and `None` security settings
remain supported. JSON/MQTT security depends on the MQTT broker and connection security; see OPC UA
Part 14 §7.3.4.1.

```
uv run pytest -v -s tests
uv run ruff check .
uv run mypy asyncua tests
uv run mypy --explicit-package-bases examples
uv run uals -u opc.tcp://localhost:4840/myserver
```
