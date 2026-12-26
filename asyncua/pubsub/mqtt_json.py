"""
Transport which sends and receives PubSub JSON messages through an injected MqttClient
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit

from ..ua.ua_json import JsonContext, JsonEncoder, JsonEncoding
from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    ApplicationDescription,
    BrokerDataSetWriterTransportDataType,
    BrokerTransportQualityOfService,
    DataSetFieldContentMask,
    DataSetWriterDataType,
    EndpointDescription,
    FieldMetaData,
    JsonDataSetMessageContentMask,
    JsonNetworkMessageContentMask,
    KeyValuePair,
    PubSubConnectionDataType,
    PubSubState,
    WriterGroupDataType,
)
from ..ua.uatypes import Byte, String, UInt16, UInt32, UInt64, Variant, VariantType
from .json_message import (
    MESSAGE_TYPE_ACTION_METADATA,
    MESSAGE_TYPE_ACTION_REQUEST,
    MESSAGE_TYPE_ACTION_RESPONDER,
    MESSAGE_TYPE_ACTION_RESPONSE,
    MESSAGE_TYPE_DATA,
    JsonActionMetaDataMsg,
    JsonActionNetworkMsg,
    JsonActionResponderMsg,
    JsonActionResponseMsg,
    JsonApplicationMsg,
    JsonConnectionMsg,
    JsonEndpointsMsg,
    JsonMetaDataMsg,
    JsonNetworkMsg,
    JsonStatusMsg,
    decode_message,
    encode_action_metadata_message,
    encode_action_network_message,
    encode_action_responder_message,
    encode_application_message,
    encode_connection_message,
    encode_endpoints_message,
    encode_metadata_message,
    encode_status_message,
    to_bytes,
)
from .mqtt import (
    CONTENT_TYPE_JSON,
    CONTENT_TYPE_JSON_GZIP,
    RETAINED_TYPES,
    TYPE_ACTION_METADATA,
    TYPE_ACTION_REQUEST,
    TYPE_ACTION_RESPONDER,
    TYPE_ACTION_RESPONSE,
    TYPE_APPLICATION,
    TYPE_CONNECTION,
    TYPE_DATA,
    TYPE_ENDPOINTS,
    TYPE_METADATA,
    TYPE_STATUS,
    MqttClient,
    MqttConnectionOptions,
    MqttHandler,
    MqttMessage,
    MqttProtocolVersion,
    MqttSettings,
    action_metadata_topic,
    action_request_topic,
    action_responder_topic,
    action_response_topic,
    build_topic,
    data_topic,
    metadata_topic,
    mqtt_publish_packet_size,
    qos_from_broker,
    validate_topic_name,
)

logger = logging.getLogger(__name__)

UA_MESSAGE_TYPE = "UAMessageType"
RetainedMessageFactory = Callable[[], MqttMessage]
TransportLimitHandler = Callable[[int, int], Awaitable[None]]


class MqttJsonTransport:
    """Sends and receives PubSub JSON messages over MQTT"""

    def __init__(
        self,
        client: MqttClient,
        settings: MqttSettings,
        publisher_id: Byte | UInt16 | UInt32 | UInt64 | String,
        on_transport_limit_exceeded: TransportLimitHandler | None = None,
    ) -> None:
        self._client = client
        self._settings = settings
        self._publisher_id = publisher_id
        self._on_transport_limit_exceeded = on_transport_limit_exceeded
        self._connected = False
        self._discovery_filters: list[str] = []
        self._retained_topics: set[str] = set()
        self._retained_factories: dict[str, RetainedMessageFactory] = {}
        self._retained_expiries: dict[str, int | None] = {}
        self._retained_changed = asyncio.Event()
        self._refresh_task: asyncio.Task[None] | None = None
        self._status_task: asyncio.Task[None] | None = None

    def get_publisher_id(self) -> Byte | UInt16 | UInt32 | UInt64 | String:
        return self._publisher_id

    @property
    def settings(self) -> MqttSettings:
        return self._settings

    def _status_topic(self) -> str:
        return build_topic(self._settings, TYPE_STATUS, str(self._publisher_id))

    def _connection_topic(self) -> str:
        return build_topic(self._settings, TYPE_CONNECTION, str(self._publisher_id))

    def _status_message(self, state: PubSubState) -> MqttMessage:
        interval = self._settings.status_interval
        cyclic = interval is not None and state is PubSubState.Operational
        now = datetime.now(UTC)
        message = JsonStatusMsg(
            PublisherId=str(self._publisher_id),
            Status=state,
            IsCyclic=cyclic,
            Timestamp=now if cyclic else None,
            NextReportTime=now + timedelta(seconds=interval) if cyclic and interval is not None else None,
        )
        return self._message(self._status_topic(), to_bytes(encode_status_message(message)), TYPE_STATUS)

    async def _publish(self, message: MqttMessage, refresh: RetainedMessageFactory | None = None) -> None:
        if (
            message.retain
            and self._client.protocol_version is MqttProtocolVersion.V50
            and message.message_expiry is None
        ):
            if self._settings.metadata_expiry is None:
                raise UaError("MQTT 5.0 retained messages require a Message Expiry Interval")
            message.message_expiry = self._settings.metadata_expiry
        limits = [
            limit
            for limit in (self._settings.max_outgoing_packet_size, getattr(self._client, "maximum_packet_size", None))
            if limit
        ]
        if limits:
            packet_size = mqtt_publish_packet_size(message, self._client.protocol_version)
            maximum = min(limits)
            if packet_size > maximum:
                if self._on_transport_limit_exceeded is not None:
                    await self._on_transport_limit_exceeded(packet_size, maximum)
                raise UaError(f"PubSubTransportLimitsExceeded: MQTT packet is {packet_size} bytes, limit is {maximum}")
        await self._client.publish(message)
        if not message.retain:
            return
        if message.payload:
            self._retained_topics.add(message.topic)
            self._retained_expiries[message.topic] = message.message_expiry
            if refresh is not None:
                self._retained_factories[message.topic] = refresh
        else:
            self._retained_topics.discard(message.topic)
            self._retained_factories.pop(message.topic, None)
            self._retained_expiries.pop(message.topic, None)
        self._retained_changed.set()
        store = self._settings.retained_topic_store
        if store is not None:
            await store.save(self._retained_registry_key(), self._retained_topics)

    def _retained_registry_key(self) -> str:
        return f"{self._settings.url}\0{self._publisher_id}"

    async def _publish_status(self, state: PubSubState) -> None:
        await self._publish(self._status_message(state), lambda: self._status_message(state))

    async def _subscribe_discovery_topics(self, expected_topics: set[str]) -> None:
        publisher_id = str(self._publisher_id)
        metadata_filter = build_topic(self._settings, TYPE_METADATA, publisher_id) + "/#"
        filters = {
            metadata_filter,
            self._status_topic(),
            self._connection_topic(),
            build_topic(self._settings, TYPE_APPLICATION, publisher_id),
            build_topic(self._settings, TYPE_ENDPOINTS, publisher_id),
            *expected_topics,
        }

        async def clear_stale(message: MqttMessage) -> None:
            if not message.retain or not message.payload:
                return
            self._retained_topics.add(message.topic)
            if message.topic not in expected_topics:
                await self._publish(MqttMessage(message.topic, b"", message.qos, retain=True))

        for topic_filter in sorted(filters):
            granted_qos = await self._client.subscribe(topic_filter, self._settings.qos, clear_stale)
            if granted_qos < self._settings.qos:
                raise UaError(f"MQTT broker granted QoS {granted_qos} for discovery filter {topic_filter}")
            self._discovery_filters.append(topic_filter)

    async def _refresh_retained(self) -> None:
        while True:
            self._retained_changed.clear()
            factories = list(self._retained_factories.items())
            intervals = [
                expiry
                for topic, _ in factories
                if (expiry := self._retained_expiries.get(topic)) is not None and expiry > 0
            ]
            if not factories or not intervals:
                await self._retained_changed.wait()
                continue
            try:
                await asyncio.wait_for(self._retained_changed.wait(), timeout=min(intervals) / 2)
                continue
            except TimeoutError:
                pass
            for topic, factory in factories:
                if self._retained_expiries.get(topic) in (None, 0):
                    continue
                try:
                    await self._publish(factory())
                except Exception:
                    logger.exception("Cannot refresh retained MQTT PubSub message")

    async def _publish_cyclic_status(self) -> None:
        interval = self._settings.status_interval
        if interval is None:
            return
        while True:
            await asyncio.sleep(interval)
            try:
                await self._publish_status(PubSubState.Operational)
            except Exception:
                logger.exception("Cannot publish cyclic MQTT PubSub status")

    def _message(self, topic: str, payload: bytes, message_type: str, qos: int | None = None) -> MqttMessage:
        content_type = CONTENT_TYPE_JSON
        if self._settings.gzip_json:
            payload = gzip.compress(payload, mtime=0)
            content_type = CONTENT_TYPE_JSON_GZIP
        message = MqttMessage(
            topic=topic,
            payload=payload,
            qos=self._settings.qos if qos is None else qos,
            retain=message_type in RETAINED_TYPES,
            content_type=content_type,
            user_properties={UA_MESSAGE_TYPE: f"ua-{message_type}"},
            message_expiry=self._settings.metadata_expiry if message_type in RETAINED_TYPES else None,
        )
        self._apply_message_properties(message, self._settings.connection_properties)
        return message

    async def start(
        self,
        announce: PubSubConnectionDataType | None = None,
        retained_topics: set[str] | None = None,
        application: ApplicationDescription | None = None,
        endpoints: list[EndpointDescription] | None = None,
    ) -> None:
        will = self._status_message(PubSubState.Error)
        options = await self._connection_options()
        await self._client.connect(options, will)
        self._connected = True
        if (
            self._settings.mqtt_version != "BestAvailable"
            and self._settings.mqtt_version != self._client.protocol_version.value
        ):
            await self._client.disconnect()
            self._connected = False
            raise UaError("The injected MQTT client negotiated a different protocol version than configured")
        if self._settings.gzip_json and self._client.protocol_version is MqttProtocolVersion.V311:
            await self._client.disconnect()
            self._connected = False
            raise UaError("MQTT JSON gzip requires MQTT 5.0 ContentType properties")
        if self._client.protocol_version is MqttProtocolVersion.V50 and self._settings.metadata_expiry is None:
            await self._client.disconnect()
            self._connected = False
            raise UaError("MQTT 5.0 requires an expiry interval for retained PubSub messages")
        try:
            expected_topics = set(retained_topics or ())
            expected_topics.add(self._status_topic())
            if announce is not None:
                expected_topics.add(self._connection_topic())
            if application is not None:
                expected_topics.add(build_topic(self._settings, TYPE_APPLICATION, str(self._publisher_id)))
            if endpoints is not None:
                expected_topics.add(build_topic(self._settings, TYPE_ENDPOINTS, str(self._publisher_id)))
            store = self._settings.retained_topic_store
            if store is not None:
                self._retained_topics.update(await store.load(self._retained_registry_key()))
                stale_topics = self._retained_topics - expected_topics
                for topic in sorted(stale_topics):
                    await self._publish(MqttMessage(topic, b"", self._settings.qos, retain=True))
            await self._subscribe_discovery_topics(expected_topics)
            await self._publish_status(PubSubState.Operational)
            if announce is not None:
                await self.send_json_connection(
                    JsonConnectionMsg(PublisherId=str(self._publisher_id), Connection=announce)
                )
            if application is not None:
                await self.send_json_application(
                    JsonApplicationMsg(PublisherId=str(self._publisher_id), Description=application)
                )
            if endpoints is not None:
                await self.send_json_endpoints(
                    JsonEndpointsMsg(PublisherId=str(self._publisher_id), Endpoints=endpoints)
                )
            if self._settings.status_interval is not None:
                self._status_task = asyncio.create_task(self._publish_cyclic_status())
            if self._client.protocol_version is MqttProtocolVersion.V50:
                self._refresh_task = asyncio.create_task(self._refresh_retained())
        except BaseException:
            try:
                await self.stop()
            except Exception:
                logger.exception("Cannot clean up MQTT transport after startup failure")
            raise

    async def _connection_options(self) -> MqttConnectionOptions:
        settings = self._settings
        address = urlsplit(settings.url)
        if address.scheme not in {"mqtt", "mqtts"} or address.hostname is None:
            raise UaError(f"Unsupported MQTT URL: {settings.url}")
        username, password = settings.username, settings.password
        if settings.credential_provider is not None:
            credentials = await settings.credential_provider(settings.resource_uri, settings.authentication_profile_uri)
            if credentials is not None:
                username, password = credentials
        supported_profile = "http://opcfoundation.org/UA-Profile/Authentication/mqtt-username"
        if settings.authentication_profile_uri not in (None, "", supported_profile):
            raise UaError(f"Unsupported MQTT authentication profile: {settings.authentication_profile_uri}")
        if settings.authentication_profile_uri == supported_profile and username is None and password is None:
            raise UaError("The MQTT username authentication profile requires credentials")
        if settings.resource_uri and username is None and password is None:
            raise UaError("ResourceUri requires a credential provider or configured MQTT credentials")
        return MqttConnectionOptions(
            url=settings.url,
            client_id=settings.client_id or str(self._publisher_id),
            protocol_version=(
                MqttProtocolVersion.V311 if settings.mqtt_version == "3.1.1" else MqttProtocolVersion.V50
            ),
            keep_alive=settings.keep_alive,
            ssl_context=settings.ssl_context or address.scheme == "mqtts",
            username=username,
            password=password,
            # §7.3.4.4: for MQTT 3.1.1 all connection properties other than ClientID
            # (passed via client_id) shall be silently discarded
            properties={} if settings.mqtt_version == "3.1.1" else self._connection_properties(),
        )

    def _connection_properties(self) -> dict[str, Any]:
        property_names = {
            "ReceiveMaximum": "receive_maximum",
            "MaximumPacketSize": "maximum_packet_size",
            "SessionExpiryInterval": "session_expiry_interval",
            "TopicAliasMaximum": "topic_alias_maximum",
            "RequestResponseInformation": "request_response_info",
            "RequestProblemInformation": "request_problem_info",
        }
        properties: dict[str, Any] = {}
        user_properties: list[tuple[str, str]] = []
        for pair in self._settings.connection_properties:
            name = str(pair.Key.Name).removeprefix("connection-")
            if name in {"MqttVersion", "MqttTopicPrefix", "ClientID"}:
                continue
            value = pair.Value.Value
            if name in property_names:
                properties[property_names[name]] = value
            else:
                user_properties.append((name, self._encode_user_property(pair.Value)))
        if user_properties:
            properties["user_property"] = user_properties
        return properties

    @staticmethod
    def _encode_user_property(value: Variant) -> str:
        if value.VariantType is VariantType.String:
            return str(value.Value)
        encoded = JsonEncoder(JsonContext(JsonEncoding.VERBOSE)).encode_variant(value)
        return json.dumps(encoded, separators=(",", ":"), ensure_ascii=False)

    async def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def stop(self) -> None:
        if not self._connected:
            return
        await self._cancel_task(self._status_task)
        await self._cancel_task(self._refresh_task)
        self._status_task = None
        self._refresh_task = None
        try:
            await self._publish_status(PubSubState.Disabled)
            if self._client.protocol_version is MqttProtocolVersion.V311:
                for topic in sorted(self._retained_topics):
                    await self._client.publish(MqttMessage(topic, b"", self._settings.qos, retain=True))
                self._retained_topics.clear()
                self._retained_factories.clear()
                self._retained_expiries.clear()
                store = self._settings.retained_topic_store
                if store is not None:
                    await store.save(self._retained_registry_key(), set())
        finally:
            for topic_filter in self._discovery_filters:
                try:
                    await self._client.unsubscribe(topic_filter)
                except Exception:
                    logger.exception("Cannot unsubscribe %s", topic_filter)
            self._discovery_filters = []
            self._connected = False
            await self._client.disconnect()

    async def subscribe(self, topic_filter: str, qos: int, handler: MqttHandler) -> int:
        return await self._client.subscribe(topic_filter, qos, handler)

    async def unsubscribe(self, topic_filter: str) -> None:
        await self._client.unsubscribe(topic_filter)

    def _apply_message_properties(self, message: MqttMessage, properties: list[KeyValuePair]) -> None:
        for pair in properties:
            name = str(pair.Key.Name)
            if not name.startswith("message-"):
                continue
            if pair.Key.NamespaceIndex != 0:
                raise UaError("MQTT message property QualifiedName must use NamespaceIndex 0")
            property_name = name.removeprefix("message-")
            value = pair.Value.Value
            if property_name == "RETAIN":
                if not isinstance(value, bool):
                    raise UaError("MQTT message RETAIN property must be Boolean")
                message.retain = value
            elif property_name == "MessageExpiryInterval":
                if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
                    raise UaError("MQTT MessageExpiryInterval must be UInt32")
                message.message_expiry = value
            else:
                if property_name == UA_MESSAGE_TYPE:
                    raise UaError(f"MQTT message property conflicts with reserved {UA_MESSAGE_TYPE}")
                if pair.Value.VariantType is VariantType.String:
                    property_value = str(value or "")
                else:
                    encoded = JsonEncoder(JsonContext(JsonEncoding.VERBOSE)).encode_variant(pair.Value)
                    property_value = json.dumps(encoded, separators=(",", ":"), ensure_ascii=False)
                message.user_properties[property_name] = property_value

    async def send_json_data(
        self,
        group: WriterGroupDataType,
        writer: DataSetWriterDataType | None,
        message: dict[str, Any] | list[Any],
        promoted_fields: dict[str, tuple[Variant, FieldMetaData]] | None = None,
    ) -> None:
        if group.Name is None:
            raise UaError("MQTT JSON requires a WriterGroup name")
        if writer is not None and writer.Name is None:
            raise UaError("MQTT JSON requires a DataSetWriter name")
        topic = data_topic(
            self._settings,
            str(self._publisher_id),
            str(group.Name),
            group.TransportSettings,
            str(writer.Name) if writer is not None else None,
            writer.TransportSettings if writer is not None else None,
        )
        qos = self._qos(group, writer)
        properties = list(getattr(group, "GroupProperties", []))
        if writer is not None:
            properties.extend(getattr(writer, "DataSetWriterProperties", []))

        def make_message(refresh: bool = False) -> MqttMessage:
            body = message
            if (
                refresh
                and isinstance(message, dict)
                and message.get("MessageType") == MESSAGE_TYPE_DATA
                and "MessageId" in message
            ):
                body = {**message, "MessageId": str(uuid.uuid4())}
            mqtt_message = self._message(topic, to_bytes(body), TYPE_DATA, qos)
            self._apply_message_properties(mqtt_message, properties)
            if promoted_fields and self._client.protocol_version is MqttProtocolVersion.V50:
                encoder = JsonEncoder(JsonContext(JsonEncoding.VERBOSE))
                for name, (value, metadata) in promoted_fields.items():
                    if name in mqtt_message.user_properties:
                        raise UaError(f"Promoted field name conflicts with MQTT user property {name}")
                    if metadata.BuiltInType == int(VariantType.String) and metadata.ValueRank == -1:
                        mqtt_message.user_properties[name] = str(value.Value)
                    else:
                        encoded = encoder.encode_variant(value)
                        mqtt_message.user_properties[name] = json.dumps(
                            encoded, separators=(",", ":"), ensure_ascii=False
                        )
            return mqtt_message

        await self._publish(make_message(), lambda: make_message(refresh=True))

    async def send_json_metadata(
        self, group: WriterGroupDataType, writer: DataSetWriterDataType, message: JsonMetaDataMsg
    ) -> None:
        if group.Name is None or writer.Name is None:
            raise UaError("MQTT metadata requires WriterGroup and DataSetWriter names")
        topic = metadata_topic(
            self._settings, str(self._publisher_id), str(group.Name), str(writer.Name), writer.TransportSettings
        )
        qos = self._qos(group, writer)

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            mqtt_message = self._message(topic, to_bytes(encode_metadata_message(updated)), TYPE_METADATA, qos)
            self._apply_message_properties(
                mqtt_message,
                [*getattr(group, "GroupProperties", []), *getattr(writer, "DataSetWriterProperties", [])],
            )
            return mqtt_message

        await self._publish(refresh(), refresh)

    async def send_json_connection(self, message: JsonConnectionMsg) -> None:
        topic = self._connection_topic()

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            return self._message(topic, to_bytes(encode_connection_message(updated)), TYPE_CONNECTION)

        await self._publish(refresh(), refresh)

    async def send_json_application(self, message: JsonApplicationMsg) -> None:
        topic = build_topic(self._settings, TYPE_APPLICATION, str(self._publisher_id))

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            return self._message(topic, to_bytes(encode_application_message(updated)), TYPE_APPLICATION)

        await self._publish(refresh(), refresh)

    async def send_json_endpoints(self, message: JsonEndpointsMsg) -> None:
        topic = build_topic(self._settings, TYPE_ENDPOINTS, str(self._publisher_id))

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            return self._message(topic, to_bytes(encode_endpoints_message(updated)), TYPE_ENDPOINTS)

        await self._publish(refresh(), refresh)

    async def send_json_action_request(
        self,
        message: JsonActionNetworkMsg,
        responder_id: str,
        writer_group_name: str,
        content_mask: JsonDataSetMessageContentMask,
        field_mask: DataSetFieldContentMask = DataSetFieldContentMask(0),
        group_transport: object | None = None,
    ) -> None:
        topic = action_request_topic(self._settings, responder_id, writer_group_name, group_transport)
        if message.ResponseAddress is None:
            raise UaError("MQTT Action request requires ResponseAddress")
        validate_topic_name(message.ResponseAddress)
        payload = encode_action_network_message(message, content_mask, field_mask)
        await self._publish(self._message(topic, to_bytes(payload), TYPE_ACTION_REQUEST))

    async def send_json_action_response(
        self,
        message: JsonActionNetworkMsg,
        responder_id: str,
        writer_group_name: str,
        response_address: str | None = None,
        content_mask: JsonDataSetMessageContentMask = JsonDataSetMessageContentMask(0),
        field_mask: DataSetFieldContentMask = DataSetFieldContentMask(0),
    ) -> None:
        topic = (
            validate_topic_name(response_address)
            if response_address is not None
            else action_response_topic(self._settings, responder_id, writer_group_name)
        )
        payload = encode_action_network_message(message, content_mask, field_mask)
        await self._publish(self._message(topic, to_bytes(payload), TYPE_ACTION_RESPONSE))

    async def send_json_action_metadata(
        self,
        message: JsonActionMetaDataMsg,
        writer_group_name: str,
        writer_transport: object | None = None,
    ) -> None:
        if message.DataSetWriterName is None and not (
            isinstance(writer_transport, BrokerDataSetWriterTransportDataType) and writer_transport.MetaDataQueueName
        ):
            raise UaError("ua-action-metadata requires DataSetWriterName or a MetaDataQueueName override")
        topic = action_metadata_topic(
            self._settings,
            str(self._publisher_id),
            writer_group_name,
            message.DataSetWriterName or "",
            writer_transport,
        )

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            return self._message(topic, to_bytes(encode_action_metadata_message(updated)), TYPE_ACTION_METADATA)

        await self._publish(refresh(), refresh)

    async def send_json_action_responder(self, message: JsonActionResponderMsg) -> None:
        topic = action_responder_topic(self._settings, str(self._publisher_id))

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            return self._message(topic, to_bytes(encode_action_responder_message(updated)), TYPE_ACTION_RESPONDER)

        await self._publish(refresh(), refresh)

    def _qos(self, group: WriterGroupDataType, writer: DataSetWriterDataType | None) -> int:
        writer_transport = writer.TransportSettings if writer is not None else None
        requested = getattr(writer_transport, "RequestedDeliveryGuarantee", None)
        if requested not in (None, BrokerTransportQualityOfService.NotSpecified):
            # §7.3.4.7.4: the QoS override applies to the writer's topic (default topic
            # derived from the DataSetWriter name when no QueueName is set).
            return qos_from_broker(requested, self._settings.qos)
        group_transport = group.TransportSettings
        requested = getattr(group_transport, "RequestedDeliveryGuarantee", None)
        return qos_from_broker(requested, self._settings.qos)

    @staticmethod
    def _message_type_for(
        decoded: (
            JsonNetworkMsg
            | JsonMetaDataMsg
            | JsonStatusMsg
            | JsonConnectionMsg
            | JsonApplicationMsg
            | JsonEndpointsMsg
            | JsonActionNetworkMsg
            | JsonActionMetaDataMsg
            | JsonActionResponderMsg
        ),
    ) -> str:
        if isinstance(decoded, JsonMetaDataMsg):
            return "ua-metadata"
        if isinstance(decoded, JsonStatusMsg):
            return "ua-status"
        if isinstance(decoded, JsonConnectionMsg):
            return "ua-connection"
        if isinstance(decoded, JsonApplicationMsg):
            return "ua-application"
        if isinstance(decoded, JsonEndpointsMsg):
            return "ua-endpoints"
        if isinstance(decoded, JsonActionMetaDataMsg):
            return MESSAGE_TYPE_ACTION_METADATA
        if isinstance(decoded, JsonActionResponderMsg):
            return MESSAGE_TYPE_ACTION_RESPONDER
        if isinstance(decoded, JsonActionNetworkMsg):
            if isinstance(decoded.Messages[0], JsonActionResponseMsg):
                return MESSAGE_TYPE_ACTION_RESPONSE
            return MESSAGE_TYPE_ACTION_REQUEST
        return MESSAGE_TYPE_DATA

    def decode(
        self,
        message: MqttMessage,
        network_mask: JsonNetworkMessageContentMask | None = None,
        dataset_mask: JsonDataSetMessageContentMask | None = None,
        field_mask: DataSetFieldContentMask = DataSetFieldContentMask(0),
    ) -> (
        JsonNetworkMsg
        | JsonMetaDataMsg
        | JsonStatusMsg
        | JsonConnectionMsg
        | JsonApplicationMsg
        | JsonEndpointsMsg
        | JsonActionNetworkMsg
        | JsonActionMetaDataMsg
        | JsonActionResponderMsg
        | None
    ):
        try:
            payload = message.payload
            if message.content_type == CONTENT_TYPE_JSON_GZIP:
                with gzip.GzipFile(fileobj=BytesIO(payload)) as stream:
                    payload = stream.read(self._settings.max_decompressed_size + 1)
                if len(payload) > self._settings.max_decompressed_size:
                    raise UaError("Compressed MQTT PubSub message exceeds max_decompressed_size")
            decoded = decode_message(
                payload,
                network_mask=network_mask,
                dataset_mask=dataset_mask,
                field_mask=field_mask,
            )
            if self._client.protocol_version is MqttProtocolVersion.V50:
                if message.content_type not in {None, CONTENT_TYPE_JSON, CONTENT_TYPE_JSON_GZIP}:
                    raise UaError("MQTT 5 PubSub message has an unsupported ContentType")
                expected_type = self._message_type_for(decoded)
                if message.user_properties.get(UA_MESSAGE_TYPE) not in (None, expected_type):
                    raise UaError(f"MQTT UAMessageType must be {expected_type}")
            if isinstance(decoded, JsonNetworkMsg):
                decoded.promoted_fields = {
                    name: value for name, value in message.user_properties.items() if name != UA_MESSAGE_TYPE
                }
            return decoded
        except Exception:
            logger.exception("Cannot decode JSON PubSub message on topic %s", message.topic)
            return None
