========================
Migrating to asyncua 3.0
========================

asyncua 3.0 changes many signatures so that a type checker can verify calls and so that failures are
visible. There is no deprecation release: code written for 2.x must be updated. The changes follow four rules:

1. The return type of a method never depends on its arguments or on the data.
2. A mode flag or a parameter that takes one item or many becomes two methods. The method for many
   items has the ``_many`` suffix.
3. A single operation that fails raises. A batch operation returns one result per item and does not raise
   because one item failed. A batch that produces values (``read_values``, ``subscribe_data_change_many``)
   returns the value or a ``ua.UaStatusCodeError`` object per item. A batch that only reports a status
   (``try_write_values``, ``unsubscribe_many``, ``delete_subscriptions``) returns a ``list[ua.StatusCode]``;
   check an item with ``is_good()`` or raise with ``check()``.
4. No ``Any`` or ``*args`` where a real type exists. A parameter that identifies another node (reference
   type, event type, base type, method) is a ``ua.NodeId``.

A 2.x argument form passed to a 3.0 method raises ``TypeError`` with a hint naming the replacement (``UaError``
for a ``Variant`` or ``DataValue`` where a Python value is expected), for example
``nodeid must be of type NodeId, got str: use ua.NodeIds.X, ua.NodeId(...), ua.NodeId.from_string(text) or node.nodeid``.
A few 2.x forms are still valid 3.0 calls with another meaning and raise nothing: ``add_object(idx, "2:Name")``
creates a node whose browse name is the text ``2:Name``.

Each section below lists the 2.x form and its 3.0 replacement.


Common recipes
==============

.. code-block:: python

    # 2.x
    ua.Variant(5)
    client.get_node("ns=2;i=3")
    ua.ObjectIds.HasComponent
    await node.get_child(["0:Objects", "2:MyObj"])
    value = await node.call_method("2:multiply", 3, 4)

    # 3.0
    ua.Variant.from_python(5)                # guesses Int64, as before
    ua.Variant.int32(5)                      # or name the type explicitly
    client.get_node_from_string("ns=2;i=3")
    ua.NodeIds.HasComponent                  # a ua.NodeId, not an int
    await node.get_child_from_string("0:Objects/2:MyObj")
    method = await node.get_child_from_string("2:multiply")
    [value] = await node.call_method(method.nodeid, 3, 4)   # always a list


ua types
========

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``ua.Variant(value)``
      - ``ua.Variant.from_python(value)``, ``ua.Variant.double(value)``, or ``ua.Variant(value, ua.VariantType.Double)``. A value without a ``VariantType`` raises ``UaError``.
    * - ``ua.Variant(other_variant)`` (copy)
      - raises ``UaError``; use ``copy.copy(other_variant)``
    * - array variant built by type guessing
      - ``ua.Variant.array(ua.VariantType.UInt32, [1, 2], dimensions=None)``
    * - ``ua.DataValue(value)``
      - ``ua.DataValue.from_python(value, varianttype=None, source_timestamp=None)`` or ``ua.DataValue(ua.Variant(...))``. A value that is not a ``Variant`` raises ``UaError``.
    * - ``ua.NodeId.from_string("nsu=...;i=1")``
      - ``ua.ExpandedNodeId.from_string(...)``; ``NodeId.from_string`` raises ``UaStringParsingError`` for ``nsu=`` and ``srv=``
    * - ``ua.ObjectIds.X`` (an ``int``) as a parameter
      - ``ua.NodeIds.X`` (a ``ua.NodeId``). Ints are no longer converted.
    * - ``ua_utils.value_to_datavalue(v)``
      - ``ua.DataValue.from_python(v)``
    * - ``methods.to_variant(*args)``
      - ``[ua.Variant.from_python(a) for a in args]``
    * - ``Argument`` filled field by field
      - ``ua.Argument.scalar(ua.NodeIds.Double, name="x")``, ``ua.Argument.array(ua.NodeIds.Double)`` (the old form still works)

``Variant()`` and ``DataValue()`` still build a Null value.

``LocalizedText.to_string()`` returns the ``LocalizedText(Locale=..., Text=...)`` form that ``from_string`` parses
back; read ``.Text`` for the text alone. The ``uals`` and ``uadiscover`` tools print the text.

Typed structures
----------------

The generated structures (``ua.ReadValueId``, ``ua.BrowseResult``, ...) are typed for type checkers. Before, every
field was ``Any`` to mypy and an unknown name to pyright, so the checks below may report code that ran by luck.

* String and ByteString fields that default to ``None`` are ``str | None`` and ``bytes | None``.
* A field declared ``ExpandedNodeId`` accepts a ``ua.NodeId``.
* A field the spec restricts to a base structure is typed with that base, or ``ua.ExtensionObject`` for an unknown
  type id: ``MonitoringParameters.Filter`` is ``ua.MonitoringFilter | ua.ExtensionObject``,
  ``AddNodesItem.NodeAttributes`` is ``ua.NodeAttributes | ua.ExtensionObject``. Narrow it with ``isinstance``.
* Fields that may hold any structure (``RequestHeader.AdditionalHeader``, the JSON PubSub payloads) stay ``Any``.
* Abstract PubSub fields such as ``WriterGroupDataType.MessageSettings`` hold an instance of the base type or a
  subtype; they were typed as a class before.

Encoding a structure now raises ``UaError`` when a field declared ``NodeId`` holds a ``ua.ExpandedNodeId`` with a
``NamespaceUri`` or a ``ServerIndex``; before, the flags were written into the NodeId, which peers cannot decode.
Resolve the namespace URI to a namespace index first. An ``ExpandedNodeId`` without them, as returned by browsing,
still encodes as a plain ``NodeId``. A ``Variant`` keeps the distinction between ``VariantType.NodeId`` and
``VariantType.ExpandedNodeId`` unchanged.


Node creation
=============

Every ``add_x`` method of ``Node`` (folder, object, variable, property, method, object type, variable type,
data type, reference type) is split in two. ``add_x`` takes a namespace index and a name, which is kept
verbatim; the server assigns the NodeId. ``add_x_with_id`` takes a ``NodeId`` and a ``QualifiedName``.
The string forms ``"ns=2;s=Name"`` and ``"2:Name"`` are gone.

.. code-block:: python

    # 2.x
    await objects.add_object(idx, "MyObject")
    await objects.add_object("ns=2;s=MyObject", "2:MyObject")
    await obj.add_variable(idx, "Var", ua.Variant(1, ua.VariantType.UInt16))
    await obj.add_method(idx, "multiply", multiply, [ua.VariantType.Int64], [ua.VariantType.Int64])

    # 3.0
    await objects.add_object(idx, "MyObject")
    await objects.add_object_with_id(ua.NodeId("MyObject", 2), ua.QualifiedName("MyObject", 2))
    await obj.add_variable(idx, "Var", 1, ua.VariantType.UInt16)
    await obj.add_variable(idx, "Array", [1, 2], varianttype=ua.VariantType.Int16)   # an Int16 array
    await obj.add_variable_with_id(nodeid, bname, ua.Variant.uint16(1))
    await obj.add_variable_with_id(nodeid, bname, ua.Variant.array(ua.VariantType.Int16, [1, 2]))
    await obj.add_method(idx, "multiply", multiply,
                         [ua.Argument.scalar(ua.NodeIds.Int64)], [ua.Argument.scalar(ua.NodeIds.Int64)])

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``add_variable(nodeid, bname, val, varianttype, datatype)``
      - ``add_variable(ns, name, value, varianttype=None, datatype=None)`` takes a Python value (a ``Variant`` raises ``UaError``); ``add_variable_with_id(nodeid, bname, value: Variant, datatype=None)``. Same for ``add_property``.
    * - ``datatype`` / ``objecttype`` given as an int
      - a ``ua.NodeId``
    * - ``add_method(*args)`` with ``VariantType``, classes, nodes
      - ``add_method(ns, name, callback, inputs: Sequence[Argument]=(), outputs: Sequence[Argument]=())`` and ``add_method_with_id``
    * - ``manage_nodes.create_x(parent, nodeid, bname, ...)``
      - ``create_x(parent, ns, name, ...)`` and ``create_x_with_id``; ``create_encoding(parent, nodeid, bname)`` keeps one form
    * - ``new_struct(server, idx, name, fields)`` with a NodeId or ``QualifiedName``
      - ``new_struct(server, ns, name, fields, is_union=False)`` and ``new_struct_with_id(server, nodeid, bname, fields)``
    * - ``new_enum(server, idx, name, values)``
      - ``new_enum(server, ns, name, fields, option_set=False)`` and ``new_enum_with_id``; the sync ``new_enum`` renamed ``values`` to ``fields`` and ``optional`` to ``option_set``
    * - ``new_struct_field(name, dtype, ...)`` with a ``VariantType`` or a node
      - ``new_struct_field(name, datatype: ua.NodeId, array=False, optional=False, description="")``
    * - ``StructNode.add_field(type_name=..., field_name=...)``
      - parameters renamed to their meaning: ``add_field(field_name, type_name, is_array=False)``; positional calls are unchanged
    * - ``instantiate(..., bname="2:Name")``
      - ``bname: ua.QualifiedName | None``
    * - ``instantiate``, ``copy_node``, ``add_object(objecttype=...)`` returned a node with a null NodeId on failure
      - raise ``UaStatusCodeError`` when the server refuses the add; before they returned a node with a null NodeId
    * - ``set_modelling_rule(None)``
      - ``remove_modelling_rule()``; ``set_modelling_rule(mandatory: bool)`` raises ``TypeError`` for a value that is not a ``bool`` (``None`` set Optional before)
    * - ``Server.create_custom_object_type(idx, "2:Name", basetype=58)`` (any ``create_custom_*_type``)
      - ``create_custom_object_type(ns, "Name", basetype=ua.NodeIds.BaseObjectType)``; the name is plain, the base type a ``NodeId``, a property datatype in the tuples a ``NodeId``, and method tuples are ``(name, callback, [Argument], [Argument])``
    * - namespace index parameter ``idx``, browse name parameter ``qname`` or ``browsename``
      - ``ns`` and ``bname``, as in node creation: ``create_custom_*_type(ns, ...)``, ``instantiate(..., ns=0)``, ``create_data_type_with_id(parent, nodeid, bname)``, ``create_encoding(parent, nodeid, bname)``, ``ua_utils.is_child_present(node, bname)``. Only calls by keyword change.


Values
======

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``node.write_value(ua.DataValue(...))``
      - ``node.write_data_value(dv)`` writes the ``DataValue`` as is
    * - ``node.write_value(ua.Variant(...))``
      - ``node.write_value(value, varianttype=None)`` takes a Python value and sets ``SourceTimestamp``; a ``Variant`` raises ``UaError``
    * - ``node.set_value(...)``, ``node.set_data_value(...)``
      - removed; use ``write_value`` / ``write_data_value``
    * - ``node.read_value()`` then a cast
      - ``node.read_value_as(float)`` checks the type and raises ``TypeError`` on a mismatch; ``read_value`` is unchanged
    * - ``read_array_dimensions()`` could return ``None``
      - returns ``[]`` for a null attribute
    * - ``read_value_rank()`` returned a ``ua.ValueRank``
      - returns a plain ``int``; ranks above 4 no longer raise
    * - a write whose array dimensions did not match the variable's ``ValueRank`` was accepted
      - rejected with ``BadTypeMismatch``, including server-side ``node.write_value()``; ``server.set_enforce_value_rank(False)`` restores the old behaviour; ``server.write_attribute_value`` is not checked

Passing a ``ua.DataValue`` to ``write_value`` raises ``UaError``: use ``write_data_value``.

A Python value keeps an explicit type when it is built with one of the ``ua`` scalar classes, wherever Python
values are taken (``write_value``, ``write_values``, ``call_method``, ``add_variable``, ``Variant.from_python``)::

    await node.write_value(ua.Int16(3))
    await client.write_values(nodes, [ua.Int16(1), ua.Double(2.5)])
    outputs = await obj.call_method(method_id, ua.Int16(3), ua.Float(1.5))

A plain ``int`` is sent as Int64 and a plain ``float`` as Double. Type checkers read ``ua.Int16`` and the other scalar
classes as ``int``, ``float``, ``str`` or ``bytes``.


Method calls
============

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``node.call_method("2:multiply", 3, 4)`` or a ``Node`` or ``QualifiedName`` as method
      - ``node.call_method(method_nodeid, 3, 4)``; the method is a ``ua.NodeId``, find it with ``get_child_from_string`` first
    * - ``call_method`` returned ``None``, a value or a list
      - always a ``list`` of Python values: ``[]``, ``[x]``, ``[x, y]``
    * - ``call_method(method, ua.Variant(...))``
      - ``call_method_with_variants(method, [ua.Variant...]) -> list[ua.Variant]``; ``call_method`` takes Python values only. The outputs are ``Variant`` objects: read ``.Value``
    * - ``methods.call_method_full(parent, methodid, *args)``
      - ``methodid`` is a ``ua.NodeId``
    * - ``UaFile.open/read/close/write`` returned the call result
      - ``open() -> int``, ``read() -> bytes``, ``close()`` and ``write()`` return ``None``
    * - ``UaDirectory.create_file`` returned a list
      - returns ``tuple[ua.NodeId, int]``

``uamethod`` behaves as before; it is now typed so that the decorated function keeps its signature.

.. code-block:: python

    [result] = await node.call_method_with_variants(method.nodeid, [ua.Variant.int16(3), ua.Variant.int16(4)])
    print(result.Value, result.VariantType)


Browsing
========

``get_children()`` browses: it returns all nodes directly related to a node.
``get_child(path)`` finds a node by name: it returns the node a ``ua.RelativePath`` leads to, a direct child being a path of one element,
and raises ``ua.UaStatusCodeError`` (``BadNoMatch``) when nothing matches.
``get_child_from_string(path)`` does the same from the text form of the path, such as ``"2:Motor"`` or ``"0:Objects/2:Motor"``.
``ua.RelativePath.from_browse_names([...])`` builds the path from ``ua.QualifiedName`` objects: use it for names with characters
reserved in the text form (``/ . < > : # ! &``) or when the ``ua.QualifiedName`` objects already exist.

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``node.get_child("2:Name")``
      - ``node.get_child_from_string("2:Name")``
    * - ``node.get_child(["0:Objects", "2:MyObj"])``
      - ``node.get_child_from_string("0:Objects/2:MyObj")``; ``node.get_child(ua.RelativePath.from_browse_names([ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObj", 2)]))`` builds the same path from ``ua.QualifiedName`` objects, with no escaping of reserved characters
    * - ``node.get_child("0:Objects/2:MyObj")``
      - ``node.get_child_from_string("0:Objects/2:MyObj")``; the path needs no leading ``/`` (``"/0:Objects/2:MyObj"`` is the same path)
    * - ``node.get_child("0:Objects/2:MyObj", return_all=True)``
      - ``client.translate_browsepaths(node.nodeid, [ua.RelativePath.from_string("0:Objects/2:MyObj")])``: every target is in ``result[0].Targets``
    * - ``node.get_children_by_path([["2:A", "2:B"]])``
      - ``client.translate_browsepaths(node.nodeid, [ua.RelativePath.from_string("2:A/2:B")])``: one ``ua.BrowsePathResult`` per path; ``raise_on_partial_error`` is removed: check each ``StatusCode``
    * - ``client.translate_browsepaths(nodeid, ["/2:A/2:B"])``
      - ``client.translate_browsepaths(nodeid, [ua.RelativePath.from_string("/2:A/2:B")])``: paths are ``ua.RelativePath`` objects
    * - ``get_path(as_string=True)``
      - ``get_path(max_length=20) -> list[Node]``; build strings from ``read_browse_name()``
    * - ``get_children(refs=ua.ObjectIds.HasComponent)``, same for ``get_references``, ``get_referenced_nodes``, ``get_children_descriptions``
      - ``refs=ua.NodeIds.HasComponent``
    * - ``add_reference(target, reftype)`` / ``delete_reference`` with a ``Node``, string or int
      - ``target`` and ``reftype`` are ``ua.NodeId``
    * - ``Node(session, "ns=2;i=3")`` or an int
      - ``Node(session, ua.NodeId(...))``; same for ``new_node``
    * - ``ua_utils.get_node_children(node, nodes)``, ``get_node_subtypes(node, nodes)``
      - the accumulator parameter is removed: ``get_node_children(node)`` returns the node and all its descendants

The ``ua.NodeId`` parameters in the tables of this page raise ``TypeError`` for a ``Node``, string or int, except
``Event(emitting_node=...)``. Run a type checker to find these calls before they run.


Subscriptions
=============

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``client.create_subscription(500, handler)``
      - unchanged
    * - ``client.create_subscription(params, handler)``
      - ``client.create_subscription_with_params(params, handler)``; same on ``Server``
    * - ``sub.subscribe_data_change(node) -> int``
      - unchanged; raises ``UaStatusCodeError`` if refused
    * - ``sub.subscribe_data_change([n1, n2]) -> list[int | StatusCode]``
      - ``sub.subscribe_data_change_many([n1, n2]) -> list[int | ua.UaStatusCodeError]``
    * - ``sub.deadband_monitor(var_or_list, ...)``
      - ``deadband_monitor(var, ...) -> int`` and ``deadband_monitor_many(vars, ...) -> list[int | UaStatusCodeError]``
    * - ``sub.unsubscribe(handle_or_list)`` checked only the first result
      - ``unsubscribe(handle)`` raises on failure; ``unsubscribe_many(handles) -> list[ua.StatusCode]`` takes the result of ``subscribe_data_change_many`` as is: an error item is skipped and its status code is returned at its position
    * - ``sub.modify_monitored_item(...)`` returned a one-element list
      - returns one ``ua.MonitoredItemModifyResult`` and raises on a bad status
    * - ``sub.subscribe_events(node, evtype)`` with nodes, strings or a single type
      - ``sub.subscribe_events(source: ua.NodeId = ua.NodeIds.Server, evtypes: Sequence[ua.NodeId] = (ua.NodeIds.BaseEventType,), queuesize=0, where_clause_generation=True)``
    * - ``sub.subscribe_events(node, evtypes, evfilter=f)``
      - ``sub.subscribe_events_with_filter(source, evfilter, queuesize=0)``
    * - ``sub.subscribe_alarms_and_conditions(node, evtypes, evfilter)``
      - ``subscribe_alarms_and_conditions(source, evtypes, queuesize=0, where_clause_generation=True)`` and ``subscribe_alarms_and_conditions_with_filter(source, evfilter)``

A failed item of a ``_many`` method is a ``UaStatusCodeError`` instance; its ``code`` attribute holds the status
code:

.. code-block:: python

    for node, result in zip(nodes, await sub.subscribe_data_change_many(nodes)):
        if isinstance(result, ua.UaStatusCodeError):
            print(node, "refused:", result)

A subscription handler passed to ``Server.create_subscription`` is typed with the ``SubscriptionHandler``
protocol, as on ``Client``.

``HaClient.subscribe_data_change(sub_name, nodeids)`` and ``HaClient.unsubscribe(nodeids)`` take a
``Sequence[ua.NodeId]``; they took nodes or node id strings before. Pass ``[node.nodeid]`` for a node and
``[ua.NodeId.from_string(s)]`` for a string.


Events
======

Default event fields
--------------------

``subscribe_events(source, evtypes)`` and ``read_event_history(...)`` without a filter no longer select every
field of the event types recursively: the alarm types needed up to 123 select clauses. Some servers or server
configurations limit the number of select clauses, and every selected field costs bandwidth in each event, so the
default set is bounded: at most 52 select clauses for a standard alarm type. The default set, built by
``get_default_event_filter`` (or ``events.get_default_filter_from_event_type``), selects for each given type and
its supertypes:

* the variables declared directly on the type (not object children such as ``ShelvingState``),
* the ``Id`` of state and transition variables (``ActiveState/Id``), but no other sub-property
  (``EnabledState/EffectiveDisplayName``, ``TransitionTime``... are left out),
* the properties, except optional ones; the optional properties of ``BaseEventType`` (``LocalTime``,
  ``ConditionClassId``...) are kept,
* the ``ConditionId`` for condition types.

Fields of custom event types are part of the default set. Fields that are not selected are ``None`` on the
received event. To get every field, as in 2.x:

.. code-block:: python

    evfilter = await client.get_event_filter([ua.NodeIds.AlarmConditionType])
    await sub.subscribe_events_with_filter(ua.NodeIds.Server, evfilter)
    await node.read_event_history_with_filter(evfilter, starttime, endtime)

``Client`` and ``Server`` build both filters from event type NodeIds: ``get_event_filter(evtypes,
where_clause_generation=True)`` selects every field, ``get_default_event_filter(evtypes, where_clause_generation=True)``
the default set. The ``events`` module functions ``get_filter_from_event_type`` and
``get_default_filter_from_event_type`` still take nodes.

Received events
---------------

An event of a standard type is built as its class from ``asyncua.common.event_objects`` (for example
``AlarmCondition``), with ``None`` for unselected fields; in 2.x it was a plain ``Event`` that raised
``AttributeError`` for a field that was not selected. Events of custom types are still ``Event`` objects.

Event generators and history
----------------------------

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``server.get_event_generator(etype, emitting_node)`` with a node, an int or an event object
      - ``get_event_generator(etype: ua.NodeId = ua.NodeIds.BaseEventType, emitting_node: ua.NodeId = ua.NodeIds.Server)``
    * - ``server.get_event_generator(MyEvent())``
      - ``get_event_generator_from_event(event, emitting_node)``
    * - ``EventGenerator.init(etype)`` with any form
      - ``init(etype: ua.NodeId, ...)`` and ``init_from_event(event, ...)``
    * - ``Event(emitting_node=2253)`` with an int
      - ``Event(emitting_node: ua.NodeId = ua.NodeIds.Server)``
    * - ``node.read_event_history(start, end, evtypes=node_or_list)``
      - ``evtypes: Sequence[ua.NodeId]``; uses the default field set
    * - (no way to pass a filter)
      - ``read_event_history_with_filter(evfilter, starttime, endtime, numvalues=0)``
    * - ``node.history_read(details)`` ignored a bad status
      - raises ``UaStatusCodeError``
    * - ``HistorySQLite`` raised ``SqlInjectionError`` for a node with a string, GUID or opaque NodeId
      - names its table ``<ns>_s=<hex of the UTF-8 string>``, ``<ns>_g=<guid>`` or ``<ns>_b=<hex of the bytes>``; numeric NodeIds keep ``<ns>_<number>``. A database written by 1.x keeps the history of a string or GUID NodeId in a table named after the plain identifier (``2_Temperature``); rename that table to read it.


Client and Server
=================

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``client.get_node("ns=2;i=3")``
      - ``client.get_node_from_string("ns=2;i=3")``
    * - ``client.get_node(85)`` or ``client.get_node(node)``
      - ``client.get_node(ua.NodeId(85, 0))``; ``get_node`` takes a ``ua.NodeId`` only. Same on ``Server``.
    * - ``import_xml(xmlstring=text)``
      - ``import_xml_string(text)``; ``import_xml(path)`` takes the path. Same split in ``XmlImporter`` (``import_xml_string``) and ``XMLParser`` (``parse_string``).
    * - ``client.read_values(nodes)``: ``None`` for a failed read
      - a ``ua.UaStatusCodeError`` object in that position
    * - ``client.write_values(nodes, values, raise_on_partial_error=True)``
      - ``write_values(nodes, values) -> None`` raises on a bad status; ``try_write_values(nodes, values) -> list[ua.StatusCode]`` never raises for a bad item
    * - ``client.write_values(nodes, [ua.DataValue(...)])``
      - ``write_data_values(nodes, datavalues) -> None`` and ``try_write_data_values(nodes, datavalues) -> list[ua.StatusCode]`` write the ``DataValue`` objects as given, so each value keeps its ``VariantType`` (a plain ``int`` passed to ``write_values`` is sent as ``Int64``, which a server rejects for an ``Int16`` node)
    * - generator passed to ``register_nodes``, ``browse_nodes``, ``delete_nodes``, ``read_values``
      - a ``Sequence`` (list or tuple); a generator gave an empty or partial result
    * - ``server.write_attribute_value(...)`` ignored a failed write
      - raises ``UaStatusCodeError``
    * - ``set_endpoint``, ``set_server_name``, ``set_security_policy``, ``disable_clock`` after ``start()`` were ignored
      - raise ``ua.UaError`` when called on a started server; call them before ``start()``
    * - ``server.default_timeout``
      - removed (it was never read)
    * - a second ``subscribe_server_callback`` for the same event replaced the first
      - both listeners are called
    * - ``client.set_values(...)`` returned the statuses
      - returns ``None``, like ``write_values``
    * - ``server.historize_node_data_change(node_or_list)``, same for ``dehistorize_node_data_change``, ``historize_node_event``, ``dehistorize_node_event``
      - take one ``Node``; loop over several nodes
    * - ``session.add_nodes(nodestoadd=...)``, ``read(params=...)``, ``call(methodstocall=...)`` and the other service methods of ``UaClient``, ``UaSession`` and ``InternalSession``
      - the argument holding the request parameters is named ``parameters`` in every service method
    * - a secure channel accepted a ``ClientNonce`` or ``ServerNonce`` of any length, or none
      - opening or renewing the channel fails with ``BadNonceInvalid`` when the nonce length does not match the security policy
    * - ``ArrayDimensions`` of ``VariableAttributes``, ``StructureField``, ``FieldMetaData`` and the other generated structures typed ``list[UInt32]``
      - typed ``list[UInt32] | None``; ``None`` is the null array used for scalars

.. code-block:: python

    values = await client.read_values(nodes)
    for node, value in zip(nodes, values):
        if isinstance(value, ua.UaStatusCodeError):
            print(node, "read failed:", value)


PubSub
======

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``set_node_value(["0:Status", "0:State"], variant)``
      - ``set_node_value("0:Status/0:State", value)``: one relative path string; the value is a Python value or a ``Variant``
    * - ``get_node_value(path)`` with a list or ``QualifiedName``
      - ``get_node_value("0:Status/0:State")``


Sync interface
==============

The sync methods now carry the signatures of their async counterparts, so a type checker sees parameters and
return types (``sync.Client.get_node`` returns a ``SyncNode``, ``SyncNode.read_value_as(int)`` an ``int``).
Every change above applies to ``asyncua.sync`` as well. In addition:

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``delete_nodes``, ``new_struct``, ``browse_nodes`` items, ``setup_self_signed_certificate`` returned lists
      - tuples stay tuples (they were turned into lists)
    * - ``server.register_namespace(url=...)``, ``server.get_namespace_index(url=...)``
      - the parameter is ``uri``
    * - ``server.load_certificate(path=...)``, ``server.load_private_key(path=...)``
      - the parameter is ``path_or_content``
    * - ``evgen.trigger(time=...)``
      - ``trigger(time_attr=None, message=None, subscription_id=None)``
    * - ``XmlExporter.build_etree(nodes, uris=...)``
      - ``build_etree(nodes, add_all_namespaces=False)``
    * - ``node.history_read_events([details])``
      - ``history_read_events(details)`` takes one ``ua.ReadEventDetails``
    * - ``client.find_servers_on_network()`` returned a list
      - returns one ``ua.FindServersOnNetworkResult``; same for ``connect_and_find_servers_on_network``
    * - ``load_type_definitions()`` said it returned a dict
      - returns ``(generators, structs)``, as the async method
    * - subscription handler typed ``Any``
      - ``asyncua.sync.SubscriptionHandler``: a handler's ``datachange_notification(node, val, data)`` receives a ``SyncNode``

The sync ``Server`` gained the async methods it lacked (``create_custom_*_type``, ``historize_*``,
``delete_nodes``, ``read_attributes``, ``set_build_info``, ``export_xml``...), and takes ``user_manager``.


Plug-in interfaces
==================

.. list-table::
    :header-rows: 1
    :widths: 45 55

    * - 2.x
      - 3.0
    * - ``UserManager`` base class whose ``get_user`` raised ``NotImplementedError``
      - ``UserManager`` is a ``Protocol``: any object with ``get_user(iserver, username, password, certificate)`` matches. It is called with keyword arguments, may be a coroutine, ``certificate`` is ``bytes | None``, and returning ``None`` denies the session.
    * - an object without ``get_user`` passed as ``user_manager`` failed at session activation
      - ``TypeError`` from ``Server(user_manager=...)`` and ``set_user_manager``
    * - ``PermissionRuleset`` base class; ``set_security_policy(..., permission_ruleset=...)`` typed for ``SimpleRoleRuleset`` only
      - ``PermissionRuleset`` is a ``Protocol``: ``check_validity(user, action_type_id, body) -> bool``; a result that is not true denies the request. An object without ``check_validity`` raises ``TypeError``.
    * - ``SecurityPolicy`` was not abstract
      - ``SecurityPolicy`` is an ``ABC``: a subclass must define ``__init__``, ``make_local_symmetric_key`` and ``make_remote_symmetric_key``, or instantiating it raises ``TypeError``

``HistoryStorageInterface`` is unchanged: subclass it and pass the instance to
``server.iserver.history_manager.set_storage(...)``.
