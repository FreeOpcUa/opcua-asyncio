"""
Example creating a standalone publisher that receives an Int32, String, Bool and ArrayInt16 matching the pubsubpublisher standalone example
"""

import asyncio
import logging
from dataclasses import dataclass, field

from asyncua import pubsub, ua
from asyncua.pubsub.udp import UdpSettings


# This Parameter must match the Publisher Settings!
@dataclass
class PubSubCFG:
    PublisherID: ua.Variant = field(default_factory=lambda: ua.Variant.from_python(ua.UInt16(1)))
    WriterId: ua.UInt16 = field(default_factory=lambda: ua.UInt16(1))
    DataSetWriterId: ua.UInt16 = field(default_factory=lambda: ua.UInt16(32))
    Url: str = "opc.udp://239.0.0.1:4840"


CFG = PubSubCFG()


def create_meta_data() -> pubsub.DataSetMeta:
    # This is the description of the incoming data
    dataset = pubsub.DataSetMeta.Create("Simple")
    dataset.add_field(pubsub.DataSetField.CreateScalar("Int32", ua.VariantType.Int32))
    dataset.add_field(pubsub.DataSetField.CreateScalar("String", ua.VariantType.String))
    dataset.add_field(pubsub.DataSetField.CreateScalar("Bool", ua.ObjectIds.Boolean))
    dataset.add_field(pubsub.DataSetField.CreateArray("ArrayInt16", ua.ObjectIds.Double))
    return dataset


async def create_reader(handler: pubsub.SubscribedDataSet) -> pubsub.ReaderGroup:
    # Register Handler to get the DataSetResults
    group_cfg = pubsub.ReaderGroupDataType("ReaderGroup1", True)
    reader = pubsub.ReaderGroup(group_cfg)
    reader_cfg = pubsub.DataSetReaderDataType(
        "SimpleDataSetReader", True, CFG.PublisherID, CFG.WriterId, CFG.DataSetWriterId
    )
    dsr = pubsub.DataSetReader(reader_cfg)
    dsr.set_subscribed(handler)
    meatadata = create_meta_data()
    await dsr.set_meta_data(meatadata)
    await reader.add_dataset_reader(dsr)
    return reader


def create_connection() -> pubsub.PubSubConnection:
    # The PublisherId here is 2 but could be any number because we are just subscribing
    return pubsub.PubSubConnection.udp_uadp("Subscriber Connection1 UDP UADP", ua.UInt16(2), UdpSettings(Url=CFG.Url))


class OnDataReceived:
    """
    This is called when a dataset is received
    """

    async def on_dataset_received(self, meta: pubsub.DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        print("Got Msg:")
        for f in fields:
            print(f"{f.Name} -> {f.Value}")

    async def on_state_change(self, meta: pubsub.DataSetMeta, state: ua.PubSubState) -> None:
        """Called when a DataSet state changes"""
        print(f"State changed {meta.Name} - {state.name}")


async def main() -> None:
    handler = OnDataReceived()
    logging.basicConfig(level=logging.INFO)
    app = pubsub.PubSub()
    con = create_connection()
    reader = await create_reader(handler)
    await con.add_reader_group(reader)
    await app.add_connection(con)
    async with app:
        while 1:
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
