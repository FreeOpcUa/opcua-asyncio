import sys

sys.path.insert(0, "../..")


from asyncua import ua
from asyncua.sync import Client

if __name__ == "__main__":
    with Client("opc.tcp://localhost:4840/freeopcua/server/") as client:
        # client = Client("opc.tcp://admin@localhost:4840/freeopcua/server/") #connect using a user

        # Client has a few methods to get proxy to UA nodes that should always be in address space such as Root or Objects
        # Node objects have methods to read and write node attributes as well as browse or populate address space
        print("Children of root are: ", client.nodes.root.get_children())

        # get a specific node knowing its node id
        # var = client.get_node(ua.NodeId(1002, 2))
        # var = client.get_node_from_string("ns=3;i=2002")
        # print(var)
        # var.read_data_value() # get value of node as a DataValue object
        # var.read_value() # get value of node as a python builtin
        # var.write_value(ua.Variant([23], ua.VariantType.Int64)) #set node value using explicit data type
        # var.write_value(3.9) # set node value using implicit data type

        # Now getting a variable node using its browse path
        myvar = client.nodes.root.get_descendant(
            ua.RelativePath.from_browse_names(
                [ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", 2), ua.QualifiedName("MyVariable", 2)]
            )
        )
        obj = client.nodes.root.get_descendant(
            ua.RelativePath.from_browse_names([ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", 2)])
        )
        print("myvar is: ", myvar)
        print("myobj is: ", obj)

        # Stacked myvar access
        # print("myvar is: ", root.get_children()[0].get_children()[1].get_variables()[0].read_value())
