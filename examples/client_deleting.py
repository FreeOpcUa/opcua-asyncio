import sys

sys.path.insert(0, "..")
import logging

from asyncua import Client, ua

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARN)

    client = Client("opc.tcp://admin@localhost:4840/freeopcua/server/")  # connect using a user
    try:
        client.connect()

        objects = client.nodes.objects
        folder = objects.add_folder_with_id(ua.NodeId.from_string("ns=2;i=3007"), ua.QualifiedName("Folder1", 2))
        var = folder.add_variable_with_id(
            ua.NodeId.from_string("ns=2;i=3008"), ua.QualifiedName("Variable1", 2), ua.Variant.from_python(3.45)
        )
        # Now getting a variable node using its browse path
        var.write_value(9.89)  # just to check it works

        results = client.delete_nodes([folder, var])
        try:
            # var.write_value(9.89) # just to check it does not work
            var.read_browse_name()
        except ua.UaStatusCodeError:
            print("The variable has been removed OK")

    finally:
        client.disconnect()
