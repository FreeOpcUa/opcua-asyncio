import argparse
import asyncio
import concurrent.futures
import logging
import math
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

try:
    from IPython import start_ipython
except ImportError:
    import code

    def start_ipython(argv: list[str] | None = None, **kwargs: Any) -> Any:
        code.interact(local=kwargs["user_ns"])


from asyncua import Client, Node, Server, sync, ua, uamethod
from asyncua.ua.uaerrors import UaError, UaStatusCodeError


def add_minimum_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-u",
        "--url",
        help="URL of OPC UA server (for example: opc.tcp://example.org:4840)",
        default="opc.tcp://localhost:4840",
        metavar="URL",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        dest="loglevel",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="WARNING",
        help="Set log level",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=int,
        default=1,
        help="Set socket timeout (NOT the diverse UA timeouts)",
    )


def add_common_args(parser: argparse.ArgumentParser, default_node: str = "i=84", require_node: bool = False) -> None:
    add_minimum_args(parser)
    parser.add_argument(
        "-n",
        "--nodeid",
        help="Fully-qualified node ID (for example: i=85). Default: root node",
        default=default_node,
        required=require_node,
        metavar="NODE",
    )
    parser.add_argument(
        "-p",
        "--path",
        help="Comma separated browse path to the node starting at NODE (for example: 3:Mybject,3:MyVariable)",
        default="",
        metavar="BROWSEPATH",
    )
    parser.add_argument("-i", "--namespace", help="Default namespace", type=int, default=0, metavar="NAMESPACE")
    parser.add_argument(
        "--security",
        help="Security settings, for example:"
        " Basic256Sha256,SignAndEncrypt,cert.der,pk.pem[,server_cert.der]. Default: None",
        default="",
    )
    parser.add_argument("--user", help="User name for authentication. Overrides the user name given in the URL.")
    parser.add_argument(
        "--password",
        help="Password name for authentication. Overrides the password given in the URL.",
    )


def _require_nodeid(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    # check that a nodeid has been given explicitly, a bit hackish...
    if args.nodeid == "i=84" and args.path == "":
        parser.print_usage()
        print(f"{parser.prog}: error: A NodeId or BrowsePath is required")
        sys.exit(1)


def parse_args(parser: argparse.ArgumentParser, requirenodeid: bool = False) -> argparse.Namespace:
    args = parser.parse_args()
    # logging.basicConfig(format="%(levelname)s: %(message)s", level=getattr(logging, args.loglevel))
    logging.basicConfig(level=getattr(logging, args.loglevel))
    if args.url and "://" not in args.url:
        logging.info("Adding default scheme %s to URL %s", ua.OPC_TCP_SCHEME, args.url)
        args.url = ua.OPC_TCP_SCHEME + "://" + args.url
    if requirenodeid:
        _require_nodeid(parser, args)
    return args


async def get_node(client: Client, args: argparse.Namespace) -> Node:
    node = client.get_node_from_string(args.nodeid)
    if args.path:
        path = args.path.split(",")
        if node.nodeid == ua.NodeId(84, 0) and path[0] == "0:Root":
            # let user specify root if not node given
            path = path[1:]
        node = await node.get_child(
            ua.RelativePath.from_browse_names([ua.QualifiedName.from_string(element) for element in path])
        )
    return node


def uaread() -> None:
    asyncio.run(_uaread())


async def _uaread() -> None:
    parser = argparse.ArgumentParser(description="Read attribute of a node, per default reads value of a node")
    add_common_args(parser)
    parser.add_argument(
        "-a",
        "--attribute",
        dest="attribute",
        type=int,
        default=ua.AttributeIds.Value,
        help="Set attribute to read",
    )
    parser.add_argument(
        "-t",
        "--datatype",
        dest="datatype",
        default="python",
        choices=["python", "variant", "datavalue"],
        help="Data type to return",
    )

    args = parse_args(parser, requirenodeid=True)

    client = Client(args.url, timeout=args.timeout)
    await _configure_client_with_args(client, args)
    await client.connect()

    try:
        node = await get_node(client, args)
        attr = await node.read_attribute(args.attribute)
        if args.datatype == "python":
            print(attr.Value.Value)  # type: ignore[union-attr]
        elif args.datatype == "variant":
            print(attr.Value)
        else:
            print(attr)
    except Exception as e:
        print(e)
        sys.exit(1)
    finally:
        await client.disconnect()
    sys.exit(0)


def _args_to_array(val: Any, array: str) -> Any:
    if array == "guess":
        if "," in val:
            array = "true"
    if array == "true":
        val = val.split(",")
    return val


def _arg_to_bool(val: str) -> bool:
    return val in ("true", "True")


def _arg_to_variant(
    val: Any,
    array: str,
    ptype: Callable[[Any], Any],
    varianttype: ua.VariantType | None = None,
) -> ua.Variant:
    val = _args_to_array(val, array)
    if isinstance(val, list):
        val = [ptype(i) for i in val]
    else:
        val = ptype(val)
    if varianttype:
        return ua.Variant(val, varianttype)
    return ua.Variant.from_python(val)


def _val_to_variant(val: str, args: argparse.Namespace) -> ua.Variant:
    array = args.array
    if args.datatype == "guess":
        if val in ("true", "True", "false", "False"):
            return _arg_to_variant(val, array, _arg_to_bool)
        try:
            return _arg_to_variant(val, array, int)
        except ValueError:
            try:
                return _arg_to_variant(val, array, float)
            except ValueError:
                return _arg_to_variant(val, array, str)
    if args.datatype == "bool":
        if val in ("1", "True", "true"):
            return ua.Variant(True, ua.VariantType.Boolean)
        return ua.Variant(False, ua.VariantType.Boolean)
    if args.datatype == "sbyte":
        return _arg_to_variant(val, array, int, ua.VariantType.SByte)
    if args.datatype == "byte":
        return _arg_to_variant(val, array, int, ua.VariantType.Byte)
    # elif args.datatype == "uint8":
    # return _arg_to_variant(val, array, int, ua.VariantType.Byte)
    if args.datatype == "uint16":
        return _arg_to_variant(val, array, int, ua.VariantType.UInt16)
    if args.datatype == "uint32":
        return _arg_to_variant(val, array, int, ua.VariantType.UInt32)
    if args.datatype == "uint64":
        return _arg_to_variant(val, array, int, ua.VariantType.UInt64)
    # elif args.datatype == "int8":
    # return ua.Variant(int(val), ua.VariantType.Int8)
    if args.datatype == "int16":
        return _arg_to_variant(val, array, int, ua.VariantType.Int16)
    if args.datatype == "int32":
        return _arg_to_variant(val, array, int, ua.VariantType.Int32)
    if args.datatype == "int64":
        return _arg_to_variant(val, array, int, ua.VariantType.Int64)
    if args.datatype == "float":
        return _arg_to_variant(val, array, float, ua.VariantType.Float)
    if args.datatype == "double":
        return _arg_to_variant(val, array, float, ua.VariantType.Double)
    if args.datatype == "string":
        return _arg_to_variant(val, array, str, ua.VariantType.String)
    if args.datatype == "datetime":
        raise NotImplementedError
    if args.datatype == "Guid":
        return _arg_to_variant(val, array, bytes, ua.VariantType.Guid)
    if args.datatype == "ByteString":
        return _arg_to_variant(val, array, bytes, ua.VariantType.ByteString)
    if args.datatype == "xml":
        return _arg_to_variant(val, array, str, ua.VariantType.XmlElement)
    if args.datatype == "nodeid":
        return _arg_to_variant(val, array, ua.NodeId.from_string, ua.VariantType.NodeId)
    if args.datatype == "expandednodeid":
        return _arg_to_variant(val, array, ua.ExpandedNodeId.from_string, ua.VariantType.ExpandedNodeId)
    if args.datatype == "statuscode":
        return _arg_to_variant(val, array, int, ua.VariantType.StatusCode)
    if args.datatype in ("qualifiedname", "browsename"):
        return _arg_to_variant(val, array, ua.QualifiedName.from_string, ua.VariantType.QualifiedName)
    if args.datatype == "LocalizedText":
        return _arg_to_variant(val, array, ua.LocalizedText, ua.VariantType.LocalizedText)
    raise ValueError(f"Invalid datatype: {args.datatype}")


async def _configure_client_with_args(client: Client, args: argparse.Namespace) -> None:
    if args.user:
        client.set_user(args.user)
    if args.password:
        client.set_password(args.password)
    await client.set_security_string(args.security)


def uawrite() -> None:
    asyncio.run(_uawrite())


async def _uawrite() -> None:
    parser = argparse.ArgumentParser(description="Write attribute of a node, per default write value of node")
    add_common_args(parser)
    parser.add_argument(
        "-a",
        "--attribute",
        dest="attribute",
        type=int,
        default=ua.AttributeIds.Value,
        help="Set attribute to read",
    )
    parser.add_argument(
        "-l",
        "--list",
        "--array",
        dest="array",
        default="guess",
        choices=["guess", "true", "false"],
        help="Value is an array",
    )
    parser.add_argument(
        "-t",
        "--datatype",
        dest="datatype",
        default="guess",
        choices=[
            "guess",
            "byte",
            "sbyte",
            "nodeid",
            "expandednodeid",
            "qualifiedname",
            "browsename",
            "string",
            "float",
            "double",
            "int16",
            "int32",
            "int64",
            "uint16",
            "uint32",
            "uint64",
            "bool",
            "string",
            "datetime",
            "bytestring",
            "xmlelement",
            "statuscode",
            "localizedtext",
        ],
        help="Data type to return",
    )
    parser.add_argument("value", help="Value to be written", metavar="VALUE")
    args = parse_args(parser, requirenodeid=True)

    client = Client(args.url, timeout=args.timeout)
    await _configure_client_with_args(client, args)
    try:
        await client.connect()
        node = await get_node(client, args)
        val = _val_to_variant(args.value, args)
        await node.write_attribute(args.attribute, ua.DataValue(val))
    except Exception as e:
        print(e)
        sys.exit(1)
    finally:
        await client.disconnect()
    sys.exit(0)


def uals() -> None:
    asyncio.run(_uals())


async def _uals() -> None:
    parser = argparse.ArgumentParser(description="Browse OPC-UA node and print result")
    add_common_args(parser)
    parser.add_argument("-l", dest="long_format", const=3, nargs="?", type=int, help="use a long listing format")
    parser.add_argument("-d", "--depth", default=1, type=int, help="Browse depth")

    args = parse_args(parser)
    if args.long_format is None:
        args.long_format = 1

    client = Client(args.url, timeout=args.timeout)
    await _configure_client_with_args(client, args)
    try:
        async with client:
            node = await get_node(client, args)
            print(f"Browsing node {node} at {args.url}\n")
            if args.long_format == 0:
                await _lsprint_0(node, args.depth - 1)
            elif args.long_format == 1:
                await _lsprint_1(node, args.depth - 1)
            else:
                await _lsprint_long(node, args.depth - 1)
    except (OSError, concurrent.futures.TimeoutError) as e:
        print(e)
        sys.exit(1)
    sys.exit(0)


def _text(text: ua.LocalizedText) -> str:
    return text.Text or ""


async def _lsprint_0(node: Node, depth: int, indent: str = "") -> None:
    if not indent:
        print("{0:30} {1:25}".format("DisplayName", "NodeId"))
        print("")
    for desc in await node.get_children_descriptions():
        print("{0}{1:30} {2:25}".format(indent, _text(desc.DisplayName), desc.NodeId.to_string()))
        if depth:
            await _lsprint_0(Node(node.session, desc.NodeId), depth - 1, indent + "  ")


async def _lsprint_1(node: Node, depth: int, indent: str = "") -> None:
    if not indent:
        print("{0:30} {1:25} {2:25} {3:25}".format("DisplayName", "NodeId", "BrowseName", "Value"))
        print("")

    for desc in await node.get_children_descriptions():
        if desc.NodeClass == ua.NodeClass.Variable:
            try:
                val = await Node(node.session, desc.NodeId).read_value()
            except UaStatusCodeError as err:
                val = "Bad (0x{0:x})".format(err.code)
            except UaError:
                print(f"Warning: Error reading {desc.NodeId}, retrying...", file=sys.stderr)
                try:
                    val = await Node(node.session, desc.NodeId).read_value()
                except UaStatusCodeError as err:
                    val = "Bad (0x{0:x})".format(err.code)
                except UaError as err:
                    val = f"Error: {err}"
            print(
                "{0}{1:30} {2!s:25} {3!s:25}, {4!s:3}".format(
                    indent,
                    _text(desc.DisplayName),
                    desc.NodeId.to_string(),
                    desc.BrowseName.to_string(),
                    val,
                )
            )
        else:
            print(
                "{0}{1:30} {2!s:25} {3!s:25}".format(
                    indent,
                    _text(desc.DisplayName),
                    desc.NodeId.to_string(),
                    desc.BrowseName.to_string(),
                )
            )
        if depth:
            await _lsprint_1(Node(node.session, desc.NodeId), depth - 1, indent + "  ")


async def _lsprint_long(pnode: Node, depth: int, indent: str = "") -> None:
    if not indent:
        print(
            "{0:30} {1:25} {2:25} {3:10} {4:30} {5:25}".format(
                "DisplayName", "NodeId", "BrowseName", "DataType", "Timestamp", "Value"
            )
        )
        print("")
    for node in await pnode.get_children():
        try:
            attrs = await node.read_attributes(
                [
                    ua.AttributeIds.DisplayName,
                    ua.AttributeIds.BrowseName,
                    ua.AttributeIds.NodeClass,
                    ua.AttributeIds.WriteMask,
                    ua.AttributeIds.UserWriteMask,
                    ua.AttributeIds.DataType,
                    ua.AttributeIds.Value,
                ]
            )
        except UaError:
            print(f"Warning: Error reading attributes for {node.nodeid}, retrying...", file=sys.stderr)
            try:
                attrs = await node.read_attributes(
                    [
                        ua.AttributeIds.DisplayName,
                        ua.AttributeIds.BrowseName,
                        ua.AttributeIds.NodeClass,
                        ua.AttributeIds.WriteMask,
                        ua.AttributeIds.UserWriteMask,
                        ua.AttributeIds.DataType,
                        ua.AttributeIds.Value,
                    ]
                )
            except UaError as err:
                print(f"{indent}{node.nodeid.to_string():25} Error reading attributes: {err}")
                continue
        name, bname, nclass, _mask, _umask, dtype, val = (attr.Value.Value for attr in attrs)  # type: ignore[union-attr]
        update = attrs[-1].ServerTimestamp
        if nclass == ua.NodeClass.Variable:
            print(
                "{0}{1:30} {2:25} {3:25} {4:10} {5!s:30} {6!s:25}".format(
                    indent,
                    _text(name),
                    node.nodeid.to_string(),
                    bname.to_string(),
                    dtype.to_string(),
                    update,
                    val,
                )
            )
        else:
            print("{0}{1:30} {2:25} {3:25}".format(indent, _text(name), node.nodeid.to_string(), bname.to_string()))
        if depth:
            await _lsprint_long(node, depth - 1, indent + "  ")


def uasubscribe() -> None:
    asyncio.run(_uasubscribe())


async def _uasubscribe() -> None:
    parser = argparse.ArgumentParser(description="Subscribe to a node and print results")
    add_common_args(parser)
    parser.add_argument(
        "-t",
        "--eventtype",
        dest="eventtype",
        default="datachange",
        choices=["datachange", "event"],
        help="Event type to subscribe to",
    )

    args = parse_args(parser, requirenodeid=False)
    if args.eventtype == "datachange":
        _require_nodeid(parser, args)
    else:
        # FIXME: this is broken, someone may have written i=84 on purpose
        if args.nodeid == "i=84" and args.path == "":
            args.nodeid = "i=2253"

    client = Client(args.url, timeout=args.timeout)
    await _configure_client_with_args(client, args)
    await client.connect()
    try:
        node = await get_node(client, args)
        async with await client.create_subscription(500) as sub:
            if args.eventtype == "datachange":
                await sub.subscribe_data_change(node)
            else:
                await sub.subscribe_events(node.nodeid)
            print("Type Ctr-C to exit")
            async for event in sub:
                print(event)
    finally:
        await client.disconnect()


def application_to_strings(app: Any) -> list[tuple[str, Any]]:
    result = [("Application URI", app.ApplicationUri)]
    optionals = [
        ("Product URI", app.ProductUri),
        ("Application Name", _text(app.ApplicationName)),
        ("Application Type", str(app.ApplicationType)),
        ("Gateway Server URI", app.GatewayServerUri),
        ("Discovery Profile URI", app.DiscoveryProfileUri),
    ]
    for n, v in optionals:
        if v:
            result.append((n, v))
    if app.DiscoveryUrls:
        for url in app.DiscoveryUrls:
            result.append(("Discovery URL", url))
    return result  # ['{}: {}'.format(n, v) for (n, v) in result]


def cert_to_string(der: bytes | None) -> str:
    from .crypto import uacrypto

    cert = uacrypto.x509_from_der(der)
    if cert is None:
        return "[no certificate]"
    return uacrypto.x509_to_string(cert)


def endpoint_to_strings(ep: Any) -> list[tuple[str, Any]]:
    result = [("Endpoint URL", ep.EndpointUrl)]
    result += application_to_strings(ep.Server)
    result += [
        ("Server Certificate", cert_to_string(ep.ServerCertificate)),
        ("Security Mode", str(ep.SecurityMode)),
        ("Security Policy URI", ep.SecurityPolicyUri),
    ]
    for tok in ep.UserIdentityTokens:
        result += [("User policy", tok.PolicyId), ("  Token type", str(tok.TokenType))]
        if tok.IssuedTokenType or tok.IssuerEndpointUrl:
            result += [
                ("  Issued Token type", tok.IssuedTokenType),
                ("  Issuer Endpoint URL", tok.IssuerEndpointUrl),
            ]
        if tok.SecurityPolicyUri:
            result.append(("  Security Policy URI", tok.SecurityPolicyUri))
    result += [
        ("Transport Profile URI", ep.TransportProfileUri),
        ("Security Level", ep.SecurityLevel),
    ]
    return result


def uaclient() -> None:
    parser = argparse.ArgumentParser(
        description="Connect to server and start python shell. root and objects nodes are available."
        "Node specificed in command line is available as mynode variable"
    )
    add_common_args(parser)
    parser.add_argument("-c", "--certificate", help="set client certificate")
    parser.add_argument("-k", "--private_key", help="set client private key")
    args = parse_args(parser)

    with sync.ThreadLoop() as tloop:
        client = sync.Client(args.url, timeout=args.timeout, tloop=tloop)
        tloop.post(_configure_client_with_args(client.aio_obj, args))
        if args.certificate:
            client.load_client_certificate(args.certificate)
        if args.private_key:
            client.load_private_key(args.private_key)

        try:
            with client:
                namespace = {
                    "client": client,
                    "root": client.nodes.root,
                    "objects": client.nodes.objects,
                    "mynode": sync.SyncNode(tloop, tloop.post(get_node(client.aio_obj, args))),
                }
                start_ipython(argv=[], user_ns=namespace)
        except (OSError, concurrent.futures.TimeoutError) as e:
            print(e)
            sys.exit(1)

    sys.exit(0)


async def _uaserver() -> None:
    parser = argparse.ArgumentParser(
        description="Run an example OPC-UA server. By importing xml definition and using uawrite "
        " command line, it is even possible to expose real data using this server"
    )
    # we set up a server, this is a bit different from other tool, so we do not reuse common arguments
    parser.add_argument(
        "-u",
        "--url",
        help="URL of OPC UA server, default is opc.tcp://0.0.0.0:4840",
        default="opc.tcp://0.0.0.0:4840",
        metavar="URL",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        dest="loglevel",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="WARNING",
        help="Set log level",
    )
    parser.add_argument("-x", "--xml", metavar="XML_FILE", help="Populate address space with nodes defined in XML")
    parser.add_argument(
        "-p",
        "--populate",
        action="store_true",
        help="Populate address space with some sample nodes",
    )
    parser.add_argument(
        "-c",
        "--disable-clock",
        action="store_true",
        help="Disable clock, to avoid seeing many write if debugging an application",
    )
    parser.add_argument(
        "-s",
        "--shell",
        action="store_true",
        help="Start python shell instead of randomly changing node values",
    )
    parser.add_argument("--certificate", help="set server certificate")
    parser.add_argument("--private_key", help="set server private key")
    args = parser.parse_args()
    logging.basicConfig(format="%(levelname)s: %(message)s", level=getattr(logging, args.loglevel))

    server = Server()
    await server.init()
    server.set_endpoint(args.url)
    if args.certificate:
        await server.load_certificate(args.certificate)
    if args.private_key:
        await server.load_private_key(args.private_key)
    server.disable_clock(args.disable_clock)
    server.set_server_name("FreeOpcUa Example Server")
    if args.xml:
        await server.import_xml(args.xml)
    if args.populate:

        @uamethod
        def multiply(parent: Any, x: float, y: float) -> float:
            print("multiply method call with parameters: ", x, y)
            return x * y

        uri = "http://examples.freeopcua.github.io"
        idx = await server.register_namespace(uri)
        objects = server.nodes.objects
        myobj = await objects.add_object(idx, "MyObject")
        mywritablevar = await myobj.add_variable(idx, "MyWritableVariable", 6.7)
        await mywritablevar.set_writable()  # Set MyVariable to be writable by clients
        myvar = await myobj.add_variable(idx, "MyVariable", 6.7)
        myarrayvar = await myobj.add_variable(idx, "MyVarArray", [6.7, 7.9])
        await myobj.add_property(idx, "MyProperty", "I am a property")
        await myobj.add_method(
            idx,
            "MyMethod",
            multiply,
            [ua.Argument.scalar(ua.NodeIds.Double), ua.Argument.scalar(ua.NodeIds.Int64)],
            [ua.Argument.scalar(ua.NodeIds.Double)],
        )

    try:
        async with server:
            if args.shell:
                start_ipython(argv=[], user_ns={**globals(), **locals()})
            elif args.populate:
                count = 0
                while True:
                    await asyncio.sleep(1)
                    await myvar.write_value(math.sin(count / 10))
                    await myarrayvar.write_value([math.sin(count / 10), math.sin(count / 100)])
                    count += 1
            else:
                while True:
                    await asyncio.sleep(1)
    except OSError as e:
        print(e)
        sys.exit(1)
    except KeyboardInterrupt:
        pass
    sys.exit(0)


def uaserver() -> None:
    asyncio.run(_uaserver())


def uadiscover() -> None:
    asyncio.run(_uadiscover())


async def _uadiscover() -> None:
    parser = argparse.ArgumentParser(
        description="Performs OPC UA discovery and prints information on servers and endpoints."
    )
    add_minimum_args(parser)
    parser.add_argument(
        "-n",
        "--network",
        action="store_true",
        help="Also send a FindServersOnNetwork request to server",
    )
    # parser.add_argument("-s",
    # "--servers",
    # action="store_false",
    # help="send a FindServers request to server")
    # parser.add_argument("-e",
    # "--endpoints",
    # action="store_false",
    # help="send a GetEndpoints request to server")
    args = parse_args(parser)

    client = Client(args.url, timeout=args.timeout)

    try:
        if args.network:
            print(f"Performing discovery at {args.url}\n")
            result = await client.connect_and_find_servers_on_network()
            for i, server_on_network in enumerate(result.Servers, start=1):
                print(f"Server {i}:")
                print(f"  Server Name: {server_on_network.ServerName}")
                print(f"  Discovery URL: {server_on_network.DiscoveryUrl}")
                print("")

        print(f"Performing discovery at {args.url}\n")
        for i, server in enumerate(await client.connect_and_find_servers(), start=1):
            print(f"Server {i}:")
            for n, v in application_to_strings(server):
                print(f"  {n}: {v}")
            print("")

        for i, ep in enumerate(await client.connect_and_get_server_endpoints(), start=1):
            print(f"Endpoint {i}:")
            for n, v in endpoint_to_strings(ep):
                print(f"  {n}: {v}")
            print("")
    except (OSError, concurrent.futures.TimeoutError) as e:
        print(e)
        sys.exit(1)

    sys.exit(0)


def print_history(o: list[ua.DataValue]) -> None:
    print("{0:30} {1:10} {2}".format("Source timestamp", "Status", "Value"))
    for d in o:
        print("{0:30} {1:10} {2}".format(str(d.SourceTimestamp), d.StatusCode.name, d.Value.Value))  # type: ignore[union-attr]


def str_to_datetime(s: str | None, default: datetime | None = None) -> datetime:
    if not s:
        if default is not None:
            return default
        return datetime.now(UTC)
    # FIXME: try different datetime formats
    for fmt in ["%Y-%m-%d", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"]:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    raise ValueError(f"Invalid datetime format: {s}")


def uahistoryread() -> None:
    asyncio.run(_uahistoryread())


async def _uahistoryread() -> None:
    parser = argparse.ArgumentParser(description="Read history of a node")
    add_common_args(parser)
    parser.add_argument(
        "--starttime",
        default=None,
        help="Start time, formatted as YYYY-MM-DD [HH:MM[:SS]]. Default: current time - one day",
    )
    parser.add_argument(
        "--endtime",
        default=None,
        help="End time, formatted as YYYY-MM-DD [HH:MM[:SS]]. Default: current time",
    )
    parser.add_argument(
        "-e",
        "--events",
        action="store_true",
        help="Read event history instead of data change history",
    )
    parser.add_argument("-l", "--limit", type=int, default=10, help="Maximum number of notfication to return")

    args = parse_args(parser, requirenodeid=True)

    client = Client(args.url, timeout=args.timeout)
    await _configure_client_with_args(client, args)
    await client.connect()
    try:
        node = await get_node(client, args)
        starttime = str_to_datetime(args.starttime, datetime.now(UTC) - timedelta(days=1))
        endtime = str_to_datetime(args.endtime, datetime.now(UTC))
        print(f"Reading raw history of node {node} at {args.url}; start at {starttime}, end at {endtime}\n")
        if args.events:
            evs = await node.read_event_history(starttime, endtime, numvalues=args.limit)
            for ev in evs:
                print(ev)
        else:
            print_history(await node.read_raw_history(starttime, endtime, numvalues=args.limit))
    except Exception as e:
        print(e)
        sys.exit(1)
    finally:
        await client.disconnect()
    sys.exit(0)


def uacall() -> None:
    asyncio.run(_uacall())


async def _uacall() -> None:
    parser = argparse.ArgumentParser(description="Call method of a node")
    add_common_args(parser)
    parser.add_argument(
        "-m",
        "--method",
        dest="method",
        type=str,
        default=None,
        help="browse name of method to call",
    )
    parser.add_argument(
        "-t",
        "--datatype",
        dest="datatype",
        default="guess",
        choices=[
            "guess",
            "byte",
            "sbyte",
            "nodeid",
            "expandednodeid",
            "qualifiedname",
            "browsename",
            "string",
            "float",
            "double",
            "int16",
            "int32",
            "int64",
            "uint16",
            "uint32",
            "uint64",
            "bool",
            "string",
            "datetime",
            "bytestring",
            "xmlelement",
            "statuscode",
            "localizedtext",
        ],
        help="Data type to return",
    )
    parser.add_argument(
        "-l",
        "--list",
        "--array",
        dest="array",
        default="guess",
        choices=["guess", "true", "false"],
        help="Value is an array",
    )
    parser.add_argument(
        "value",
        help="Comma separated value(s) to use for call to method, if any",
        nargs="?",
        metavar="VALUE",
    )

    args = parse_args(parser, requirenodeid=True)

    client = Client(args.url, timeout=args.timeout)
    await _configure_client_with_args(client, args)
    await client.connect()
    try:
        node = await get_node(client, args)
        if args.value is None:
            val = []
        else:
            val = [_val_to_variant(v, args) for v in args.value.split(",")]

        if args.method is not None:
            method = await node.get_child(
                ua.RelativePath.from_browse_names([ua.QualifiedName.from_string(args.method)])
            )
        else:
            methods = await node.get_methods()
            if len(methods) == 0:
                raise ValueError("No methods in selected node and no method given")
            method = methods[0]
        result = await node.call_method_with_variants(method.nodeid, val)
        print(f"resulting result_variants={result}")
    except Exception as e:
        print(e)
        sys.exit(1)
    finally:
        await client.disconnect()
    sys.exit(0)


def uageneratestructs() -> None:
    asyncio.run(_uageneratestructs())


async def _uageneratestructs() -> None:
    parser = argparse.ArgumentParser(
        description="Generate a Python module from the xml structure definition (.bsd),"
        " the node argument is typically a children of i=93"
    )
    add_common_args(parser, require_node=True)
    parser.add_argument(
        "-o",
        "--output",
        dest="output_path",
        required=True,
        type=str,
        default=None,
        help="The python file to be generated.",
    )
    args = parse_args(parser, requirenodeid=True)

    client = Client(args.url, timeout=args.timeout)
    await _configure_client_with_args(client, args)
    await client.connect()
    try:
        node = await get_node(client, args)
        generators, _ = await client.load_type_definitions([node])
        generators[0].save_to_file(args.output_path, True)
    finally:
        await client.disconnect()
