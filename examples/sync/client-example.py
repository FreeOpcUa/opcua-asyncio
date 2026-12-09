import logging
import sys

sys.path.insert(0, "..")


from asyncua import ua
from asyncua.common.subscription import DataChangeEvent, OpcEvent
from asyncua.sync import Client, ThreadLoop

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARN)

    with ThreadLoop() as tloop:
        with Client("opc.tcp://localhost:4840/freeopcua/server/", tloop=tloop) as client:
            client.load_type_definitions()
            print("Objects node is: ", client.nodes.objects)
            print("Children of root are: ", client.nodes.root.get_children())

            uri = "http://examples.freeopcua.github.io"
            idx = client.get_namespace_index(uri)
            myvar = client.nodes.root.get_descendant(
                ua.RelativePath.from_browse_names(
                    [
                        ua.QualifiedName("Objects", 0),
                        ua.QualifiedName("MyObject", idx),
                        ua.QualifiedName("MyVariable", idx),
                    ]
                )
            )
            obj = client.nodes.root.get_descendant(
                ua.RelativePath.from_browse_names([ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", idx)])
            )
            print("myvar is: ", myvar)

            with client.create_subscription(500) as sub:
                sub.subscribe_data_change(myvar)
                sub.subscribe_events()

                multiply = obj.get_child(ua.QualifiedName("multiply", idx))
                res = obj.call_method(multiply.nodeid, 3, 4)
                print("method result is: ", res)

                for _ in range(5):
                    event = sub.next_event(timeout=5)
                    match event:
                        case DataChangeEvent(node=node, value=value):
                            print("Python: New data change event", node, value)
                        case OpcEvent(event=evt):
                            print("Python: New event", evt)
