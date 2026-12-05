#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <open62541/plugin/accesscontrol_default.h>
#include <open62541/plugin/create_certificate.h>
#include <open62541/plugin/historydata/history_data_backend_memory.h>
#include <open62541/plugin/historydata/history_data_gathering_default.h>
#include <open62541/plugin/historydata/history_database_default.h>
#include <open62541/plugin/log_stdout.h>
#include <open62541/plugin/pki_default.h>
#include <open62541/server.h>
#include <open62541/server_config_default.h>

#define NS_SIMULATION_URI "http://www.prosysopc.com/OPCUA/SimulationNodes/"
#define NS_STATIC_URI "http://www.prosysopc.com/OPCUA/StaticNodes"
#define NS_SAMPLE_URI "http://www.prosysopc.com/OPCUA/SampleAddressSpace"

#define DEFAULT_PORT 4841
#define SIGNAL_PERIOD_MS 1000
#define HISTORY_SIZE 10000
#define OPERATION_LIMIT 10000
#define SINUSOID_AMPLITUDE 2.0
#define SINUSOID_PERIOD_S 20.0
#define LEVEL_PERIOD_S 30.0
#define LEVEL_HIGH_HIGH_LIMIT 90.0
#define LEVEL_HIGH_LIMIT 70.0
#define LEVEL_LOW_LIMIT 30.0
#define LEVEL_LOW_LOW_LIMIT 10.0

#define READ_WRITE                                                                                         \
    (UA_ACCESSLEVELMASK_READ | UA_ACCESSLEVELMASK_WRITE | UA_ACCESSLEVELMASK_STATUSWRITE |                 \
     UA_ACCESSLEVELMASK_TIMESTAMPWRITE)

enum { CONSTANT = 1001, COUNTER, RANDOM, SAWTOOTH, SINUSOID, SQUARE, TRIANGLE };

typedef struct {
    const char *name;
    UA_UInt32 type;
    UA_UInt32 data_type;
    UA_Int32 value_rank;
} StaticVariable;

static const StaticVariable scalars[] = {
    {"Boolean", UA_TYPES_BOOLEAN, 0, UA_VALUERANK_SCALAR},
    {"SByte", UA_TYPES_SBYTE, 0, UA_VALUERANK_SCALAR},
    {"Byte", UA_TYPES_BYTE, 0, UA_VALUERANK_SCALAR},
    {"Int16", UA_TYPES_INT16, 0, UA_VALUERANK_SCALAR},
    {"UInt16", UA_TYPES_UINT16, 0, UA_VALUERANK_SCALAR},
    {"Int32", UA_TYPES_INT32, 0, UA_VALUERANK_SCALAR},
    {"UInt32", UA_TYPES_UINT32, 0, UA_VALUERANK_SCALAR},
    {"Int64", UA_TYPES_INT64, 0, UA_VALUERANK_SCALAR},
    {"UInt64", UA_TYPES_UINT64, 0, UA_VALUERANK_SCALAR},
    {"Float", UA_TYPES_FLOAT, 0, UA_VALUERANK_SCALAR},
    {"Double", UA_TYPES_DOUBLE, 0, UA_VALUERANK_SCALAR},
    {"String", UA_TYPES_STRING, 0, UA_VALUERANK_SCALAR},
    {"DateTime", UA_TYPES_DATETIME, 0, UA_VALUERANK_SCALAR},
    {"GUID", UA_TYPES_GUID, 0, UA_VALUERANK_SCALAR},
    {"ByteString", UA_TYPES_BYTESTRING, 0, UA_VALUERANK_SCALAR},
    {"XmlElement", UA_TYPES_XMLELEMENT, 0, UA_VALUERANK_SCALAR},
    {"NodeId", UA_TYPES_NODEID, 0, UA_VALUERANK_SCALAR},
    {"ExpandedNodeId", UA_TYPES_EXPANDEDNODEID, 0, UA_VALUERANK_SCALAR},
    {"StatusCode", UA_TYPES_STATUSCODE, 0, UA_VALUERANK_SCALAR},
    {"QualifiedName", UA_TYPES_QUALIFIEDNAME, 0, UA_VALUERANK_SCALAR},
    {"LocalizedText", UA_TYPES_LOCALIZEDTEXT, 0, UA_VALUERANK_SCALAR},
    {"Duration", UA_TYPES_DOUBLE, UA_NS0ID_DURATION, UA_VALUERANK_SCALAR},
    {"UtcTime", UA_TYPES_DATETIME, UA_NS0ID_UTCTIME, UA_VALUERANK_SCALAR},
    {"LocaleId", UA_TYPES_STRING, UA_NS0ID_LOCALEID, UA_VALUERANK_SCALAR},
    {"ImageBMP", UA_TYPES_BYTESTRING, UA_NS0ID_IMAGEBMP, UA_VALUERANK_SCALAR},
    {"ImageGIF", UA_TYPES_BYTESTRING, UA_NS0ID_IMAGEGIF, UA_VALUERANK_SCALAR},
    {"ImageJPG", UA_TYPES_BYTESTRING, UA_NS0ID_IMAGEJPG, UA_VALUERANK_SCALAR},
    {"ImagePNG", UA_TYPES_BYTESTRING, UA_NS0ID_IMAGEPNG, UA_VALUERANK_SCALAR},
    {"Enumeration", UA_TYPES_INT32, UA_NS0ID_SERVERSTATE, UA_VALUERANK_SCALAR},
    {"Number", UA_TYPES_DOUBLE, UA_NS0ID_NUMBER, UA_VALUERANK_SCALAR},
    {"Integer", UA_TYPES_INT32, UA_NS0ID_INTEGER, UA_VALUERANK_SCALAR},
    {"UInteger", UA_TYPES_UINT32, UA_NS0ID_UINTEGER, UA_VALUERANK_SCALAR},
    {"Variant", UA_TYPES_INT32, UA_NS0ID_BASEDATATYPE, UA_VALUERANK_ANY},
};

static const StaticVariable arrays[] = {
    {"BooleanArray", UA_TYPES_BOOLEAN, 0, UA_VALUERANK_ONE_DIMENSION},
    {"SByteArray", UA_TYPES_SBYTE, 0, UA_VALUERANK_ONE_DIMENSION},
    {"ByteArray", UA_TYPES_BYTE, 0, UA_VALUERANK_ONE_DIMENSION},
    {"Int16Array", UA_TYPES_INT16, 0, UA_VALUERANK_ONE_DIMENSION},
    {"UInt16Array", UA_TYPES_UINT16, 0, UA_VALUERANK_ONE_DIMENSION},
    {"Int32Array", UA_TYPES_INT32, 0, UA_VALUERANK_ONE_DIMENSION},
    {"UInt32Array", UA_TYPES_UINT32, 0, UA_VALUERANK_ONE_DIMENSION},
    {"Int64Array", UA_TYPES_INT64, 0, UA_VALUERANK_ONE_DIMENSION},
    {"UInt64Array", UA_TYPES_UINT64, 0, UA_VALUERANK_ONE_DIMENSION},
    {"FloatArray", UA_TYPES_FLOAT, 0, UA_VALUERANK_ONE_DIMENSION},
    {"DoubleArray", UA_TYPES_DOUBLE, 0, UA_VALUERANK_ONE_DIMENSION},
    {"StringArray", UA_TYPES_STRING, 0, UA_VALUERANK_ONE_DIMENSION},
    {"DateTimeArray", UA_TYPES_DATETIME, 0, UA_VALUERANK_ONE_DIMENSION},
    {"GUIDArrayArray", UA_TYPES_GUID, 0, UA_VALUERANK_ONE_DIMENSION},
    {"ByteStringArray", UA_TYPES_BYTESTRING, 0, UA_VALUERANK_ONE_DIMENSION},
    {"XmlElementArray", UA_TYPES_XMLELEMENT, 0, UA_VALUERANK_ONE_DIMENSION},
    {"QualifiedNameArray", UA_TYPES_QUALIFIEDNAME, 0, UA_VALUERANK_ONE_DIMENSION},
    {"LocalizedTextArray", UA_TYPES_LOCALIZEDTEXT, 0, UA_VALUERANK_ONE_DIMENSION},
    {"VariantArray", UA_TYPES_VARIANT, UA_NS0ID_BASEDATATYPE, UA_VALUERANK_ONE_DIMENSION},
};

static UA_UInt16 ns_simulation;
static UA_UInt16 ns_static;
static UA_UInt16 ns_sample;
static UA_DateTime start_time;
static UA_NodeId level_alarm;
static bool level_alarm_active;

static void check(UA_StatusCode status, const char *action) {
    if(status == UA_STATUSCODE_GOOD)
        return;
    fprintf(stderr, "%s failed: %s\n", action, UA_StatusCode_name(status));
    exit(1);
}

static UA_NodeId static_id(char *name) {
    return UA_NODEID_STRING(ns_static, name);
}

static UA_NodeId sample_id(char *name) {
    return UA_NODEID_STRING(ns_sample, name);
}

static UA_NodeId ns0(UA_UInt32 identifier) {
    return UA_NODEID_NUMERIC(0, identifier);
}

static void add_object(UA_Server *server, UA_NodeId id, UA_NodeId parent, UA_UInt32 reference, char *name,
                       UA_UInt32 type, UA_Byte event_notifier) {
    UA_ObjectAttributes attributes = UA_ObjectAttributes_default;
    attributes.displayName = UA_LOCALIZEDTEXT("", name);
    attributes.eventNotifier = event_notifier;
    check(UA_Server_addObjectNode(server, id, parent, ns0(reference), UA_QUALIFIEDNAME(id.namespaceIndex, name),
                                  ns0(type), attributes, NULL, NULL),
          name);
}

static void add_folder(UA_Server *server, UA_NodeId id, UA_NodeId parent, char *name) {
    add_object(server, id, parent, UA_NS0ID_ORGANIZES, name, UA_NS0ID_FOLDERTYPE, 0);
}

static UA_VariableAttributes variable_attributes(char *name, const UA_Variant *value, UA_NodeId data_type,
                                                 UA_Int32 value_rank, UA_Byte access_level) {
    static UA_UInt32 any_length = 0;
    UA_VariableAttributes attributes = UA_VariableAttributes_default;
    attributes.displayName = UA_LOCALIZEDTEXT("", name);
    attributes.value = *value;
    attributes.dataType = data_type;
    attributes.valueRank = value_rank;
    attributes.accessLevel = access_level;
    if(value_rank == UA_VALUERANK_ONE_DIMENSION) {
        attributes.arrayDimensions = &any_length;
        attributes.arrayDimensionsSize = 1;
    }
    return attributes;
}

static void add_variable(UA_Server *server, UA_NodeId id, UA_NodeId parent, UA_UInt32 reference,
                         UA_QualifiedName browse_name, UA_UInt32 type, UA_VariableAttributes attributes) {
    UA_NodeId created;
    check(UA_Server_addVariableNode(server, id, parent, ns0(reference), browse_name, ns0(type), attributes, NULL,
                                    &created),
          (const char *)browse_name.name.data);
    check(UA_Server_setVariableNodeDynamic(server, created, true), "keeping written source timestamps");
}

static void add_scalar(UA_Server *server, UA_NodeId id, UA_NodeId parent, char *name, const void *value,
                       UA_UInt32 type, UA_Byte access_level) {
    UA_Variant variant;
    UA_Variant_setScalar(&variant, (void *)(uintptr_t)value, &UA_TYPES[type]);
    add_variable(server, id, parent, UA_NS0ID_HASCOMPONENT, UA_QUALIFIEDNAME(id.namespaceIndex, name),
                 UA_NS0ID_BASEDATAVARIABLETYPE,
                 variable_attributes(name, &variant, UA_TYPES[type].typeId, UA_VALUERANK_SCALAR, access_level));
}

static void add_property(UA_Server *server, UA_NodeId id, UA_NodeId parent, char *name, UA_Variant value,
                         UA_Int32 value_rank) {
    add_variable(server, id, parent, UA_NS0ID_HASPROPERTY, UA_QUALIFIEDNAME(0, name), UA_NS0ID_PROPERTYTYPE,
                 variable_attributes(name, &value, value.type->typeId, value_rank, READ_WRITE));
}

static void *initial_value(const UA_DataType *type) {
    void *value = UA_new(type);
    if(type == &UA_TYPES[UA_TYPES_STRING] || type == &UA_TYPES[UA_TYPES_BYTESTRING])
        *(UA_String *)value = UA_STRING_ALLOC("open62541");
    if(type == &UA_TYPES[UA_TYPES_XMLELEMENT])
        *(UA_String *)value = UA_STRING_ALLOC("<open62541/>");
    if(type == &UA_TYPES[UA_TYPES_LOCALIZEDTEXT])
        *(UA_LocalizedText *)value = UA_LOCALIZEDTEXT_ALLOC("en", "open62541");
    if(type == &UA_TYPES[UA_TYPES_QUALIFIEDNAME])
        *(UA_QualifiedName *)value = UA_QUALIFIEDNAME_ALLOC(0, "open62541");
    if(type == &UA_TYPES[UA_TYPES_DATETIME])
        *(UA_DateTime *)value = UA_DateTime_now();
    return value;
}

static void add_static_variable(UA_Server *server, UA_NodeId parent, const StaticVariable *variable) {
    const UA_DataType *type = &UA_TYPES[variable->type];
    char *name = (char *)(uintptr_t)variable->name;
    UA_Variant value;
    if(variable->value_rank == UA_VALUERANK_ONE_DIMENSION)
        UA_Variant_setArray(&value, UA_Array_new(3, type), 3, type);
    else
        UA_Variant_setScalar(&value, initial_value(type), type);
    UA_NodeId data_type = variable->data_type ? ns0(variable->data_type) : type->typeId;
    add_variable(server, static_id(name), parent, UA_NS0ID_HASCOMPONENT, UA_QUALIFIEDNAME(ns_static, name),
                 UA_NS0ID_BASEDATAVARIABLETYPE,
                 variable_attributes(name, &value, data_type, variable->value_rank, READ_WRITE));
}

static void add_static_variables(UA_Server *server) {
    add_folder(server, static_id("StaticVariables"), static_id("StaticData"), "StaticVariables");
    for(size_t i = 0; i < sizeof scalars / sizeof scalars[0]; i++)
        add_static_variable(server, static_id("StaticVariables"), &scalars[i]);
    add_folder(server, static_id("StaticArrayVariables"), static_id("StaticData"), "StaticArrayVariables");
    for(size_t i = 0; i < sizeof arrays / sizeof arrays[0]; i++)
        add_static_variable(server, static_id("StaticArrayVariables"), &arrays[i]);
}

static void add_access_level_variables(UA_Server *server) {
    UA_Int32 value = 1;
    UA_NodeId folder = static_id("AccessLevels");
    add_folder(server, folder, static_id("StaticData"), "AccessLevels");
    add_scalar(server, static_id("AccessLevelCurrentRead"), folder, "AccessLevelCurrentRead", &value,
               UA_TYPES_INT32, UA_ACCESSLEVELMASK_READ);
    add_scalar(server, static_id("AccessLevelCurrentWrite"), folder, "AccessLevelCurrentWrite", &value,
               UA_TYPES_INT32, UA_ACCESSLEVELMASK_WRITE);
    add_scalar(server, static_id("AccessLevelCurrentReadNotUser"), folder, "AccessLevelCurrentReadNotUser",
               &value, UA_TYPES_INT32, READ_WRITE);
    add_scalar(server, static_id("AccessLevelCurrentWriteNotUser"), folder, "AccessLevelCurrentWriteNotUser",
               &value, UA_TYPES_INT32, READ_WRITE);
}

static bool has_string_id(const UA_NodeId *node, const char *name) {
    UA_String expected = UA_STRING((char *)(uintptr_t)name);
    return node->namespaceIndex == ns_static && node->identifierType == UA_NODEIDTYPE_STRING &&
           UA_String_equal(&node->identifier.string, &expected);
}

static UA_Byte user_access_level(UA_Server *server, UA_AccessControl *access_control,
                                 const UA_NodeId *session, void *session_context, const UA_NodeId *node,
                                 void *node_context) {
    if(has_string_id(node, "AccessLevelCurrentReadNotUser"))
        return UA_ACCESSLEVELMASK_WRITE;
    if(has_string_id(node, "AccessLevelCurrentWriteNotUser"))
        return UA_ACCESSLEVELMASK_READ;
    return 0xFF;
}

static UA_Boolean deny_add_node(UA_Server *server, UA_AccessControl *access_control, const UA_NodeId *session,
                                void *session_context, const UA_AddNodesItem *item) {
    return false;
}

static void begin_data_item(UA_Server *server, char *name, UA_UInt32 type, UA_Variant value,
                            UA_Int32 value_rank) {
    UA_VariableAttributes attributes =
        variable_attributes(name, &value, value.type->typeId, value_rank, READ_WRITE);
    check(UA_Server_addNode_begin(server, UA_NODECLASS_VARIABLE, static_id(name), static_id("DataItems"),
                                  ns0(UA_NS0ID_HASCOMPONENT), UA_QUALIFIEDNAME(ns_static, name), ns0(type),
                                  &attributes, &UA_TYPES[UA_TYPES_VARIABLEATTRIBUTES], NULL, NULL),
          name);
}

static void add_analog_item(UA_Server *server, char *name, char *range_id, UA_Variant value,
                            UA_Int32 value_rank) {
    UA_Range range = {-100.0, 100.0};
    UA_EUInformation units;
    UA_EUInformation_init(&units);
    units.namespaceUri = UA_STRING("http://www.opcfoundation.org/UA/units/un/cefact");
    units.unitId = 4408652;
    units.displayName = UA_LOCALIZEDTEXT("", "°C");
    units.description = UA_LOCALIZEDTEXT("", "degree Celsius");
    UA_Variant range_value;
    UA_Variant units_value;
    UA_Variant_setScalar(&range_value, &range, &UA_TYPES[UA_TYPES_RANGE]);
    UA_Variant_setScalar(&units_value, &units, &UA_TYPES[UA_TYPES_EUINFORMATION]);
    begin_data_item(server, name, UA_NS0ID_ANALOGITEMTYPE, value, value_rank);
    add_property(server, range_id ? static_id(range_id) : UA_NODEID_NULL, static_id(name), "EURange", range_value,
                 UA_VALUERANK_SCALAR);
    add_property(server, UA_NODEID_NULL, static_id(name), "EngineeringUnits", units_value, UA_VALUERANK_SCALAR);
    check(UA_Server_addNode_finish(server, static_id(name)), name);
    UA_Server_setVariableNodeDynamic(server, static_id(name), true);
}

static void add_discrete_items(UA_Server *server) {
    UA_Boolean state = true;
    UA_UInt32 selected = 1;
    UA_LocalizedText names[] = {UA_LOCALIZEDTEXT("", "Off"), UA_LOCALIZEDTEXT("", "Slow"),
                                UA_LOCALIZEDTEXT("", "Fast")};
    UA_Variant value;
    UA_Variant text;
    UA_Variant_setScalar(&value, &state, &UA_TYPES[UA_TYPES_BOOLEAN]);
    begin_data_item(server, "TwoStateDiscreteItem", UA_NS0ID_TWOSTATEDISCRETETYPE, value, UA_VALUERANK_SCALAR);
    UA_Variant_setScalar(&text, &names[2], &UA_TYPES[UA_TYPES_LOCALIZEDTEXT]);
    add_property(server, UA_NODEID_NULL, static_id("TwoStateDiscreteItem"), "TrueState", text,
                 UA_VALUERANK_SCALAR);
    UA_Variant_setScalar(&text, &names[0], &UA_TYPES[UA_TYPES_LOCALIZEDTEXT]);
    add_property(server, UA_NODEID_NULL, static_id("TwoStateDiscreteItem"), "FalseState", text,
                 UA_VALUERANK_SCALAR);
    check(UA_Server_addNode_finish(server, static_id("TwoStateDiscreteItem")), "TwoStateDiscreteItem");

    UA_Variant_setScalar(&value, &selected, &UA_TYPES[UA_TYPES_UINT32]);
    begin_data_item(server, "MultiStateDiscreteItem", UA_NS0ID_MULTISTATEDISCRETETYPE, value,
                    UA_VALUERANK_SCALAR);
    UA_Variant_setArray(&text, names, 3, &UA_TYPES[UA_TYPES_LOCALIZEDTEXT]);
    add_property(server, UA_NODEID_NULL, static_id("MultiStateDiscreteItem"), "EnumStrings", text,
                 UA_VALUERANK_ONE_DIMENSION);
    check(UA_Server_addNode_finish(server, static_id("MultiStateDiscreteItem")), "MultiStateDiscreteItem");
}

static void add_data_items(UA_Server *server) {
    UA_Double number = 21.5;
    UA_Int32 numbers[] = {1, 2, 3};
    UA_Variant value;
    add_folder(server, static_id("DataItems"), static_id("StaticData"), "DataItems");
    UA_Variant_setScalar(&value, &number, &UA_TYPES[UA_TYPES_DOUBLE]);
    add_analog_item(server, "DoubleAnalogItem", "DoubleAnalogItem/0:EURange", value, UA_VALUERANK_SCALAR);
    UA_Variant_setArray(&value, numbers, 3, &UA_TYPES[UA_TYPES_INT32]);
    add_analog_item(server, "Int32AnalogItemArray", NULL, value, UA_VALUERANK_ONE_DIMENSION);
    add_discrete_items(server);
}

static void add_static_data(UA_Server *server) {
    add_folder(server, static_id("StaticData"), ns0(UA_NS0ID_OBJECTSFOLDER), "StaticData");
    add_static_variables(server);
    add_access_level_variables(server);
    add_data_items(server);
    add_folder(server, static_id("DeepFolder"), static_id("StaticData"), "DeepFolder");
    add_object(server, static_id("DeepObject01"), static_id("DeepFolder"), UA_NS0ID_HASCOMPONENT, "DeepObject01",
               UA_NS0ID_BASEOBJECTTYPE, 0);
    add_object(server, static_id("DeepObject02"), static_id("DeepObject01"), UA_NS0ID_HASCOMPONENT,
               "DeepObject02", UA_NS0ID_BASEOBJECTTYPE, 0);
}

static void add_signal(UA_Server *server, UA_UInt32 id, char *name, UA_UInt32 type) {
    UA_Variant value;
    UA_Variant_setScalar(&value, UA_new(&UA_TYPES[type]), &UA_TYPES[type]);
    UA_VariableAttributes attributes =
        variable_attributes(name, &value, UA_TYPES[type].typeId, UA_VALUERANK_SCALAR,
                            UA_ACCESSLEVELMASK_READ | UA_ACCESSLEVELMASK_HISTORYREAD);
    attributes.historizing = id == COUNTER;
    add_variable(server, UA_NODEID_NUMERIC(ns_simulation, id), UA_NODEID_STRING(ns_simulation, "85/0:Simulation"),
                 UA_NS0ID_ORGANIZES, UA_QUALIFIEDNAME(ns_simulation, name), UA_NS0ID_BASEDATAVARIABLETYPE,
                 attributes);
}

static void add_simulation(UA_Server *server) {
    add_folder(server, UA_NODEID_STRING(ns_simulation, "85/0:Simulation"), ns0(UA_NS0ID_OBJECTSFOLDER),
               "Simulation");
    add_signal(server, CONSTANT, "Constant", UA_TYPES_DOUBLE);
    add_signal(server, COUNTER, "Counter", UA_TYPES_INT32);
    add_signal(server, RANDOM, "Random", UA_TYPES_DOUBLE);
    add_signal(server, SAWTOOTH, "Sawtooth", UA_TYPES_DOUBLE);
    add_signal(server, SINUSOID, "Sinusoid", UA_TYPES_DOUBLE);
    add_signal(server, SQUARE, "Square", UA_TYPES_DOUBLE);
    add_signal(server, TRIANGLE, "Triangle", UA_TYPES_DOUBLE);
}

static void record_counter_history(UA_Server *server, UA_HistoryDataGathering gathering) {
    UA_NodeId counter = UA_NODEID_NUMERIC(ns_simulation, COUNTER);
    UA_HistorizingNodeIdSettings settings;
    memset(&settings, 0, sizeof settings);
    settings.historizingBackend = UA_HistoryDataBackend_Memory(1, HISTORY_SIZE);
    settings.maxHistoryDataResponseSize = HISTORY_SIZE;
    settings.historizingUpdateStrategy = UA_HISTORIZINGUPDATESTRATEGY_VALUESET;
    check(gathering.registerNodeId(server, gathering.context, &counter, settings), "history of Counter");
}

static UA_StatusCode my_method(UA_Server *server, const UA_NodeId *session, void *session_context,
                               const UA_NodeId *method, void *method_context, const UA_NodeId *object,
                               void *object_context, size_t input_size, const UA_Variant *input,
                               size_t output_size, UA_Variant *output) {
    UA_String sin_name = UA_STRING("sin");
    UA_String cos_name = UA_STRING("cos");
    UA_String tan_name = UA_STRING("tan");
    UA_String pow_name = UA_STRING("pow");
    const UA_String *operation = input[0].data;
    UA_Double parameter = *(UA_Double *)input[1].data;
    UA_Double radians = parameter * M_PI / 180.0;
    UA_Double result;
    if(UA_String_equal(operation, &sin_name))
        result = sin(radians);
    else if(UA_String_equal(operation, &cos_name))
        result = cos(radians);
    else if(UA_String_equal(operation, &tan_name))
        result = tan(radians);
    else if(UA_String_equal(operation, &pow_name))
        result = parameter * parameter;
    else
        return UA_STATUSCODE_BADINVALIDARGUMENT;
    return UA_Variant_setScalarCopy(output, &result, &UA_TYPES[UA_TYPES_DOUBLE]);
}

static UA_Argument argument(char *name, UA_UInt32 type) {
    UA_Argument result;
    UA_Argument_init(&result);
    result.name = UA_STRING(name);
    result.dataType = UA_TYPES[type].typeId;
    result.valueRank = UA_VALUERANK_SCALAR;
    return result;
}

static void add_my_method(UA_Server *server) {
    UA_Argument inputs[] = {argument("Operation", UA_TYPES_STRING), argument("Parameter", UA_TYPES_DOUBLE)};
    UA_Argument output = argument("Result", UA_TYPES_DOUBLE);
    UA_MethodAttributes attributes = UA_MethodAttributes_default;
    attributes.displayName = UA_LOCALIZEDTEXT("", "MyMethod");
    attributes.executable = true;
    attributes.userExecutable = true;
    check(UA_Server_addMethodNode(server, sample_id("MyMethod"), sample_id("MyDevice"),
                                  ns0(UA_NS0ID_HASCOMPONENT), UA_QUALIFIEDNAME(ns_sample, "MyMethod"),
                                  attributes, my_method, 2, inputs, 1, &output, NULL, NULL),
          "MyMethod");
}

static void set_alarm_field(UA_Server *server, char *field, const void *value, UA_UInt32 type) {
    UA_Variant variant;
    UA_Variant_setScalar(&variant, (void *)(uintptr_t)value, &UA_TYPES[type]);
    check(UA_Server_setConditionField(server, level_alarm, &variant, UA_QUALIFIEDNAME(0, field)), field);
}

static void set_alarm_state(UA_Server *server, char *state, UA_Boolean active) {
    UA_Variant variant;
    UA_Variant_setScalar(&variant, &active, &UA_TYPES[UA_TYPES_BOOLEAN]);
    check(UA_Server_setConditionVariableFieldProperty(server, level_alarm, &variant, UA_QUALIFIEDNAME(0, state),
                                                      UA_QUALIFIEDNAME(0, "Id")),
          state);
}

static void add_alarm_limit(UA_Server *server, char *name, UA_Double limit) {
    check(UA_Server_addConditionOptionalField(server, level_alarm, ns0(UA_NS0ID_LIMITALARMTYPE),
                                              UA_QUALIFIEDNAME(0, name), NULL),
          name);
    set_alarm_field(server, name, &limit, UA_TYPES_DOUBLE);
}

static void add_level_alarm(UA_Server *server) {
    check(UA_Server_createCondition(server, sample_id("MyLevel.Alarm"), ns0(UA_NS0ID_EXCLUSIVELEVELALARMTYPE),
                                    UA_QUALIFIEDNAME(ns_sample, "MyLevelAlarm"), sample_id("MyLevel"),
                                    UA_NODEID_NULL, &level_alarm),
          "MyLevelAlarm");
    check(UA_Server_addReference(server, sample_id("MyDevice"), ns0(UA_NS0ID_HASCOMPONENT),
                                 UA_EXPANDEDNODEID_STRING(ns_sample, "MyLevel.Alarm"), true),
          "MyLevelAlarm reference");
    check(UA_Server_addReference(server, ns0(UA_NS0ID_SERVER), ns0(UA_NS0ID_HASNOTIFIER),
                                 UA_EXPANDEDNODEID_STRING(ns_sample, "MyDevice"), true),
          "MyDevice notifier");
    add_alarm_limit(server, "HighHighLimit", LEVEL_HIGH_HIGH_LIMIT);
    add_alarm_limit(server, "HighLimit", LEVEL_HIGH_LIMIT);
    add_alarm_limit(server, "LowLimit", LEVEL_LOW_LIMIT);
    add_alarm_limit(server, "LowLowLimit", LEVEL_LOW_LOW_LIMIT);
    set_alarm_state(server, "EnabledState", true);
}

static void add_my_device(UA_Server *server) {
    UA_Double level = 0;
    UA_Boolean enabled = true;
    add_folder(server, sample_id("MyObjects"), ns0(UA_NS0ID_OBJECTSFOLDER), "MyObjects");
    add_object(server, sample_id("MyDevice"), sample_id("MyObjects"), UA_NS0ID_ORGANIZES, "MyDevice",
               UA_NS0ID_BASEOBJECTTYPE, UA_EVENTNOTIFIER_SUBSCRIBE_TO_EVENT | UA_EVENTNOTIFIER_HISTORY_READ);
    add_scalar(server, sample_id("MyLevel"), sample_id("MyDevice"), "MyLevel", &level, UA_TYPES_DOUBLE,
               READ_WRITE);
    add_scalar(server, sample_id("MySwitch"), sample_id("MyDevice"), "MySwitch", &enabled, UA_TYPES_BOOLEAN,
               READ_WRITE);
    add_my_method(server);
    add_level_alarm(server);
}

static void write_now(UA_Server *server, UA_NodeId node, const void *value, UA_UInt32 type) {
    UA_DataValue data_value;
    UA_DataValue_init(&data_value);
    UA_Variant_setScalar(&data_value.value, (void *)(uintptr_t)value, &UA_TYPES[type]);
    data_value.hasValue = true;
    data_value.hasSourceTimestamp = true;
    data_value.sourceTimestamp = UA_DateTime_now();
    UA_Server_writeDataValue(server, node, data_value);
}

static void write_signal(UA_Server *server, UA_UInt32 id, UA_Double value) {
    write_now(server, UA_NODEID_NUMERIC(ns_simulation, id), &value, UA_TYPES_DOUBLE);
}

static UA_Double triangle(UA_Double seconds, UA_Double period) {
    UA_Double phase = fmod(seconds, period) / period;
    return phase < 0.5 ? 2 * phase : 2 - 2 * phase;
}

static void update_level_alarm(UA_Server *server, UA_Double level) {
    bool active = level > LEVEL_HIGH_LIMIT;
    if(active == level_alarm_active)
        return;
    level_alarm_active = active;
    UA_LocalizedText message = UA_LOCALIZEDTEXT("", active ? "Level exceeded" : "Level is normal");
    UA_UInt16 severity = active ? 500 : 100;
    UA_Boolean retain = active;
    UA_DateTime now = UA_DateTime_now();
    set_alarm_field(server, "Message", &message, UA_TYPES_LOCALIZEDTEXT);
    set_alarm_field(server, "Severity", &severity, UA_TYPES_UINT16);
    set_alarm_field(server, "Retain", &retain, UA_TYPES_BOOLEAN);
    set_alarm_field(server, "Time", &now, UA_TYPES_DATETIME);
    set_alarm_state(server, "ActiveState", active);
    UA_Server_triggerConditionEvent(server, level_alarm, sample_id("MyLevel"), NULL);
}

static void update_signals(UA_Server *server, void *data) {
    static UA_Int32 counter;
    UA_Double seconds = (UA_Double)(UA_DateTime_nowMonotonic() - start_time) / UA_DATETIME_SEC;
    UA_Double level = 100 * triangle(seconds, LEVEL_PERIOD_S);
    counter = (counter + 1) % 1000;
    write_now(server, UA_NODEID_NUMERIC(ns_simulation, COUNTER), &counter, UA_TYPES_INT32);
    write_signal(server, CONSTANT, 1.0);
    write_signal(server, RANDOM, 2.0 * rand() / RAND_MAX - 1.0);
    write_signal(server, SAWTOOTH, fmod(seconds, SINUSOID_PERIOD_S) / SINUSOID_PERIOD_S);
    write_signal(server, SINUSOID, SINUSOID_AMPLITUDE * sin(2 * M_PI * seconds / SINUSOID_PERIOD_S));
    write_signal(server, SQUARE, fmod(seconds, SINUSOID_PERIOD_S) < SINUSOID_PERIOD_S / 2 ? 1.0 : -1.0);
    write_signal(server, TRIANGLE, triangle(seconds, SINUSOID_PERIOD_S));
    write_now(server, sample_id("MyLevel"), &level, UA_TYPES_DOUBLE);
    update_level_alarm(server, level);
}

static void create_certificate(UA_ByteString *certificate, UA_ByteString *private_key) {
    UA_String subject[] = {UA_STRING_STATIC("C=NO"), UA_STRING_STATIC("O=asyncua"),
                           UA_STRING_STATIC("CN=open62541 simulation server")};
    UA_String alternative_names[] = {UA_STRING_STATIC("DNS:localhost"),
                                     UA_STRING_STATIC("URI:urn:open62541.server.application")};
    check(UA_CreateCertificate(UA_Log_Stdout, subject, 3, alternative_names, 2, UA_CERTIFICATEFORMAT_DER, NULL,
                               private_key, certificate),
          "certificate creation");
}

static void trust_every_certificate(UA_CertificateVerification *verification) {
    if(verification->clear)
        verification->clear(verification);
    UA_CertificateVerification_AcceptAll(verification);
}

static void configure(UA_ServerConfig *config, UA_UInt16 port) {
    static UA_UsernamePasswordLogin logins[] = {
        {UA_STRING_STATIC("asyncua"), UA_STRING_STATIC("asyncua")},
    };
    UA_ByteString certificate = UA_BYTESTRING_NULL;
    UA_ByteString private_key = UA_BYTESTRING_NULL;
    create_certificate(&certificate, &private_key);
    check(UA_ServerConfig_setDefaultWithSecurityPolicies(config, port, &certificate, &private_key, NULL, 0, NULL,
                                                         0, NULL, 0),
          "server configuration");
    check(UA_AccessControl_default(config, true,
                                   &config->securityPolicies[config->securityPoliciesSize - 1].policyUri, 1,
                                   logins),
          "access control");
    trust_every_certificate(&config->secureChannelPKI);
    trust_every_certificate(&config->sessionPKI);
    config->accessControl.getUserAccessLevel = user_access_level;
    config->maxNodesPerRead = OPERATION_LIMIT;
    config->maxNodesPerWrite = OPERATION_LIMIT;
    config->maxNodesPerMethodCall = OPERATION_LIMIT;
    config->maxNodesPerBrowse = OPERATION_LIMIT;
    config->maxNodesPerRegisterNodes = OPERATION_LIMIT;
    config->maxNodesPerTranslateBrowsePathsToNodeIds = OPERATION_LIMIT;
    config->maxNodesPerNodeManagement = OPERATION_LIMIT;
    config->maxMonitoredItemsPerCall = OPERATION_LIMIT;
    config->accessControl.allowAddNode = deny_add_node;
}

int main(int argc, char **argv) {
    UA_UInt16 port = argc > 1 ? (UA_UInt16)atoi(argv[1]) : DEFAULT_PORT;
    UA_Server *server = UA_Server_new();
    UA_ServerConfig *config = UA_Server_getConfig(server);
    configure(config, port);
    UA_HistoryDataGathering gathering = UA_HistoryDataGathering_Default(1);
    config->historyDatabase = UA_HistoryDatabase_default(gathering);

    ns_simulation = UA_Server_addNamespace(server, NS_SIMULATION_URI);
    ns_static = UA_Server_addNamespace(server, NS_STATIC_URI);
    ns_sample = UA_Server_addNamespace(server, NS_SAMPLE_URI);
    start_time = UA_DateTime_nowMonotonic();
    add_simulation(server);
    add_static_data(server);
    add_my_device(server);
    record_counter_history(server, gathering);
    check(UA_Server_addRepeatedCallback(server, update_signals, NULL, SIGNAL_PERIOD_MS, NULL), "signal timer");

    UA_StatusCode status = UA_Server_runUntilInterrupt(server);
    UA_Server_delete(server);
    return status == UA_STATUSCODE_GOOD ? 0 : 1;
}
