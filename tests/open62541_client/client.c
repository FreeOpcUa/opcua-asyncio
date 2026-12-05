#include <math.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

#include <open62541/client.h>
#include <open62541/client_config_default.h>
#include <open62541/client_highlevel.h>
#include <open62541/client_subscriptions.h>
#include <open62541/plugin/log_stdout.h>
#include <open62541/util.h>

#define EXAMPLE_NAMESPACE "http://examples.freeopcua.github.io"
#define TEMPORARY_NODE_NAME "Open62541Temporary"
#define LARGE_ARRAY_LENGTH 100000

typedef void (*TestFunction)(UA_Client *client);

typedef struct {
    const char *name;
    TestFunction run;
} Test;

typedef struct {
    size_t count;
    UA_Variant last;
} Notifications;

static Test tests[128];
static size_t test_count;
static bool current_test_failed;
static const char *server_url;
static UA_UInt16 ns;

#define TEST(name)                                                             \
    static void name(UA_Client *client);                                       \
    __attribute__((constructor)) static void register_##name(void) {           \
        tests[test_count++] = (Test){#name, name};                             \
    }                                                                          \
    static void name(UA_Client *client)

#define CHECK(condition)                                                       \
    do {                                                                       \
        if(!(condition)) {                                                     \
            fail(__LINE__, "%s", #condition);                                  \
            return;                                                            \
        }                                                                      \
    } while(0)

#define CHECK_STATUS(expression, expected)                                     \
    do {                                                                       \
        UA_StatusCode status_ = (expression);                                  \
        if(status_ != (expected)) {                                            \
            fail(__LINE__, "%s returned %s, expected %s", #expression,         \
                 UA_StatusCode_name(status_), UA_StatusCode_name(expected));   \
            return;                                                            \
        }                                                                      \
    } while(0)

#define CHECK_GOOD(expression) CHECK_STATUS(expression, UA_STATUSCODE_GOOD)

static void fail(int line, const char *format, ...) {
    if(current_test_failed)
        return;
    current_test_failed = true;
    char message[512];
    va_list arguments;
    va_start(arguments, format);
    vsnprintf(message, sizeof message, format, arguments);
    va_end(arguments);
    printf("line %d: %s", line, message);
}

static UA_Client *new_client(void) {
    UA_ClientConfig config;
    memset(&config, 0, sizeof config);
    config.logging = UA_Log_Stdout_new(UA_LOGLEVEL_ERROR);
    UA_ClientConfig_setDefault(&config);
    return UA_Client_newWithConfig(&config);
}

static bool string_equals(UA_String string, const char *expected) {
    return string.length == strlen(expected) && memcmp(string.data, expected, string.length) == 0;
}

static bool is_string(const UA_Variant *value, const char *expected) {
    return UA_Variant_hasScalarType(value, &UA_TYPES[UA_TYPES_STRING]) &&
           string_equals(*(UA_String *)value->data, expected);
}

static bool is_double_array(const UA_Variant *value, const UA_Double *expected, size_t length) {
    return UA_Variant_hasArrayType(value, &UA_TYPES[UA_TYPES_DOUBLE]) && value->arrayLength == length &&
           memcmp(value->data, expected, length * sizeof(UA_Double)) == 0;
}

static UA_NodeId resolve(UA_Client *client, const char *path) {
    char names[256];
    char relative_path[512] = "";
    snprintf(names, sizeof names, "%s", path);
    for(char *name = strtok(names, "/"); name; name = strtok(NULL, "/")) {
        size_t used = strlen(relative_path);
        snprintf(relative_path + used, sizeof relative_path - used, "/%u:%s", ns, name);
    }
    UA_BrowsePath browse_path;
    UA_BrowsePath_init(&browse_path);
    browse_path.startingNode = UA_NODEID_NUMERIC(0, UA_NS0ID_OBJECTSFOLDER);
    UA_RelativePath_parse(&browse_path.relativePath, UA_STRING(relative_path));
    UA_TranslateBrowsePathsToNodeIdsRequest request;
    UA_TranslateBrowsePathsToNodeIdsRequest_init(&request);
    request.browsePaths = &browse_path;
    request.browsePathsSize = 1;
    UA_TranslateBrowsePathsToNodeIdsResponse response =
        UA_Client_Service_translateBrowsePathsToNodeIds(client, request);
    if(response.resultsSize != 1 || response.results[0].targetsSize < 1)
        return UA_NODEID_NULL;
    return response.results[0].targets[0].targetId.nodeId;
}

static UA_StatusCode read_value(UA_Client *client, const char *path, UA_Variant *value) {
    UA_Variant_init(value);
    return UA_Client_readValueAttribute(client, resolve(client, path), value);
}

static UA_StatusCode write_value(UA_Client *client, const char *path, const UA_Variant *value) {
    return UA_Client_writeValueAttribute(client, resolve(client, path), value);
}

static UA_StatusCode write_string(UA_Client *client, const char *path, char *text) {
    UA_String string = UA_STRING(text);
    UA_Variant value;
    UA_Variant_setScalar(&value, &string, &UA_TYPES[UA_TYPES_STRING]);
    return write_value(client, path, &value);
}

static UA_StatusCode write_double_array(UA_Client *client, const char *path, UA_Double *values, size_t length) {
    UA_Variant value;
    UA_Variant_setArray(&value, values, length, &UA_TYPES[UA_TYPES_DOUBLE]);
    return write_value(client, path, &value);
}

static UA_DataValue read_attribute(UA_Client *client, UA_NodeId node, UA_AttributeId attribute, char *index_range) {
    UA_ReadValueId item;
    UA_ReadValueId_init(&item);
    item.nodeId = node;
    item.attributeId = attribute;
    if(index_range)
        item.indexRange = UA_STRING(index_range);
    UA_ReadRequest request;
    UA_ReadRequest_init(&request);
    request.timestampsToReturn = UA_TIMESTAMPSTORETURN_BOTH;
    request.nodesToRead = &item;
    request.nodesToReadSize = 1;
    UA_ReadResponse response = UA_Client_Service_read(client, request);
    UA_DataValue result;
    UA_DataValue_init(&result);
    result.hasStatus = true;
    result.status = response.responseHeader.serviceResult;
    if(response.resultsSize == 1)
        result = response.results[0];
    return result;
}

static UA_BrowseResponse browse(UA_Client *client, UA_NodeId node, UA_BrowseDirection direction,
                                UA_UInt32 reference_type, UA_UInt32 max_references) {
    UA_BrowseDescription description;
    UA_BrowseDescription_init(&description);
    description.nodeId = node;
    description.browseDirection = direction;
    description.referenceTypeId = UA_NODEID_NUMERIC(0, reference_type);
    description.includeSubtypes = true;
    description.resultMask = UA_BROWSERESULTMASK_ALL;
    UA_BrowseRequest request;
    UA_BrowseRequest_init(&request);
    request.requestedMaxReferencesPerNode = max_references;
    request.nodesToBrowse = &description;
    request.nodesToBrowseSize = 1;
    return UA_Client_Service_browse(client, request);
}

static bool has_reference_named(const UA_BrowseResponse *response, const char *name) {
    if(response->resultsSize != 1)
        return false;
    for(size_t i = 0; i < response->results[0].referencesSize; i++)
        if(string_equals(response->results[0].references[i].browseName.name, name))
            return true;
    return false;
}

static UA_StatusCode call(UA_Client *client, const char *method, size_t input_size, const UA_Variant *input,
                          size_t *output_size, UA_Variant **output) {
    char path[128];
    snprintf(path, sizeof path, "MyObject/%s", method);
    return UA_Client_call(client, resolve(client, "MyObject"), resolve(client, path), input_size, input,
                          output_size, output);
}

static UA_Variant int64_variant(UA_Int64 *value) {
    UA_Variant variant;
    UA_Variant_setScalar(&variant, value, &UA_TYPES[UA_TYPES_INT64]);
    return variant;
}

static void on_data_change(UA_Client *client, UA_UInt32 subscription, void *subscription_context,
                           UA_UInt32 monitored_item, void *context, UA_DataValue *value) {
    Notifications *notifications = context;
    notifications->count++;
    UA_Variant_clear(&notifications->last);
    UA_Variant_copy(&value->value, &notifications->last);
}

static void on_event(UA_Client *client, UA_UInt32 subscription, void *subscription_context,
                     UA_UInt32 monitored_item, void *context, size_t field_count, UA_Variant *fields) {
    Notifications *notifications = context;
    notifications->count++;
}

static UA_UInt32 create_subscription(UA_Client *client, UA_Double publishing_interval) {
    UA_CreateSubscriptionRequest request = UA_CreateSubscriptionRequest_default();
    request.requestedPublishingInterval = publishing_interval;
    UA_CreateSubscriptionResponse response = UA_Client_Subscriptions_create(client, request, NULL, NULL, NULL);
    if(response.responseHeader.serviceResult != UA_STATUSCODE_GOOD)
        return 0;
    return response.subscriptionId;
}

static UA_MonitoredItemCreateResult monitor(UA_Client *client, UA_UInt32 subscription, UA_NodeId node,
                                            Notifications *notifications, UA_DataChangeFilter *filter) {
    memset(notifications, 0, sizeof *notifications);
    UA_MonitoredItemCreateRequest item = UA_MonitoredItemCreateRequest_default(node);
    item.requestedParameters.samplingInterval = 50;
    if(filter)
        UA_ExtensionObject_setValueNoDelete(&item.requestedParameters.filter, filter,
                                            &UA_TYPES[UA_TYPES_DATACHANGEFILTER]);
    return UA_Client_MonitoredItems_createDataChange(client, subscription, UA_TIMESTAMPSTORETURN_BOTH, item,
                                                     notifications, on_data_change, NULL);
}

static void run_until_count(UA_Client *client, const size_t *count, size_t expected, UA_UInt32 timeout_ms) {
    UA_DateTime deadline = UA_DateTime_nowMonotonic() + timeout_ms * UA_DATETIME_MSEC;
    while(*count < expected && UA_DateTime_nowMonotonic() < deadline)
        UA_Client_run_iterate(client, 20);
}

static void run_for(UA_Client *client, UA_UInt32 duration_ms) {
    size_t never_reached = 0;
    run_until_count(client, &never_reached, 1, duration_ms);
}

TEST(get_endpoints_offers_an_unencrypted_anonymous_endpoint) {
    size_t endpoint_count = 0;
    UA_EndpointDescription *endpoints = NULL;
    UA_Client *discovery = new_client();
    CHECK_GOOD(UA_Client_getEndpoints(discovery, server_url, &endpoint_count, &endpoints));
    UA_Client_delete(discovery);
    bool found = false;
    for(size_t i = 0; i < endpoint_count; i++) {
        const UA_EndpointDescription *endpoint = &endpoints[i];
        if(endpoint->securityMode != UA_MESSAGESECURITYMODE_NONE)
            continue;
        CHECK(string_equals(endpoint->securityPolicyUri, "http://opcfoundation.org/UA/SecurityPolicy#None"));
        CHECK(string_equals(endpoint->transportProfileUri,
                            "http://opcfoundation.org/UA-Profile/Transport/uatcp-uasc-uabinary"));
        for(size_t j = 0; j < endpoint->userIdentityTokensSize; j++)
            found |= endpoint->userIdentityTokens[j].tokenType == UA_USERTOKENTYPE_ANONYMOUS;
    }
    CHECK(found);
}

TEST(find_servers_returns_the_example_server) {
    size_t server_count = 0;
    UA_ApplicationDescription *servers = NULL;
    UA_Client *discovery = new_client();
    CHECK_GOOD(UA_Client_findServers(discovery, server_url, 0, NULL, 0, NULL, &server_count, &servers));
    UA_Client_delete(discovery);
    CHECK(server_count >= 1);
    CHECK(string_equals(servers[0].applicationName.text, "FreeOpcUa Example Server"));
    CHECK(servers[0].applicationType == UA_APPLICATIONTYPE_SERVER ||
          servers[0].applicationType == UA_APPLICATIONTYPE_CLIENTANDSERVER);
    CHECK(servers[0].applicationUri.length > 0);
    CHECK(servers[0].discoveryUrlsSize >= 1);
}

TEST(namespace_array_contains_the_example_namespace) {
    UA_Variant value;
    UA_Variant_init(&value);
    CHECK_GOOD(UA_Client_readValueAttribute(client, UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER_NAMESPACEARRAY), &value));
    CHECK(UA_Variant_hasArrayType(&value, &UA_TYPES[UA_TYPES_STRING]));
    CHECK(value.arrayLength > ns);
    const UA_String *namespaces = value.data;
    CHECK(string_equals(namespaces[0], "http://opcfoundation.org/UA/"));
    CHECK(string_equals(namespaces[ns], EXAMPLE_NAMESPACE));
}

TEST(server_status_reports_a_running_server) {
    UA_Variant value;
    UA_Variant_init(&value);
    CHECK_GOOD(UA_Client_readValueAttribute(client, UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER_SERVERSTATUS), &value));
    CHECK(UA_Variant_hasScalarType(&value, &UA_TYPES[UA_TYPES_SERVERSTATUSDATATYPE]));
    const UA_ServerStatusDataType *status = value.data;
    CHECK(status->state == UA_SERVERSTATE_RUNNING);
    CHECK(status->startTime <= status->currentTime);
    CHECK(llabs(status->currentTime - UA_DateTime_now()) < 5 * 60 * UA_DATETIME_SEC);
    CHECK(status->buildInfo.productName.length > 0);
}

TEST(server_status_children_are_readable) {
    UA_Variant state;
    UA_Variant current_time;
    UA_Variant_init(&state);
    UA_Variant_init(&current_time);
    CHECK_GOOD(UA_Client_readValueAttribute(client, UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER_SERVERSTATUS_STATE),
                                            &state));
    CHECK(UA_Variant_hasScalarType(&state, &UA_TYPES[UA_TYPES_INT32]) ||
          UA_Variant_hasScalarType(&state, &UA_TYPES[UA_TYPES_SERVERSTATE]));
    CHECK(*(UA_Int32 *)state.data == UA_SERVERSTATE_RUNNING);
    CHECK_GOOD(UA_Client_readValueAttribute(
        client, UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER_SERVERSTATUS_CURRENTTIME), &current_time));
    CHECK(UA_Variant_hasScalarType(&current_time, &UA_TYPES[UA_TYPES_DATETIME]));
    CHECK(llabs(*(UA_DateTime *)current_time.data - UA_DateTime_now()) < 5 * 60 * UA_DATETIME_SEC);
}

TEST(server_array_and_service_level_are_readable) {
    UA_Variant server_array;
    UA_Variant service_level;
    UA_Variant_init(&server_array);
    UA_Variant_init(&service_level);
    CHECK_GOOD(
        UA_Client_readValueAttribute(client, UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER_SERVERARRAY), &server_array));
    CHECK(UA_Variant_hasArrayType(&server_array, &UA_TYPES[UA_TYPES_STRING]));
    CHECK(server_array.arrayLength >= 1);
    CHECK_GOOD(
        UA_Client_readValueAttribute(client, UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER_SERVICELEVEL), &service_level));
    CHECK(UA_Variant_hasScalarType(&service_level, &UA_TYPES[UA_TYPES_BYTE]));
    CHECK(*(UA_Byte *)service_level.data == 255);
}

TEST(browse_objects_folder_lists_the_example_nodes) {
    UA_BrowseResponse response = browse(client, UA_NODEID_NUMERIC(0, UA_NS0ID_OBJECTSFOLDER),
                                        UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_HIERARCHICALREFERENCES, 0);
    CHECK_GOOD(response.responseHeader.serviceResult);
    CHECK(response.resultsSize == 1);
    CHECK_GOOD(response.results[0].statusCode);
    CHECK(has_reference_named(&response, "Server"));
    CHECK(has_reference_named(&response, "MyObject"));
    CHECK(has_reference_named(&response, "Device0001"));
    CHECK(has_reference_named(&response, "myEmptyFolder"));
    CHECK(has_reference_named(&response, "MyXMLFolder"));
}

TEST(browse_result_describes_the_referenced_node) {
    UA_BrowseResponse response = browse(client, resolve(client, "MyObject"), UA_BROWSEDIRECTION_FORWARD,
                                        UA_NS0ID_HASCOMPONENT, 0);
    CHECK(response.resultsSize == 1);
    const UA_ReferenceDescription *variable = NULL;
    for(size_t i = 0; i < response.results[0].referencesSize; i++)
        if(string_equals(response.results[0].references[i].browseName.name, "MyVariable"))
            variable = &response.results[0].references[i];
    CHECK(variable != NULL);
    CHECK(variable->isForward);
    CHECK(variable->browseName.namespaceIndex == ns);
    CHECK(variable->nodeClass == UA_NODECLASS_VARIABLE);
    CHECK(string_equals(variable->displayName.text, "MyVariable"));
    UA_NodeId has_component = UA_NODEID_NUMERIC(0, UA_NS0ID_HASCOMPONENT);
    UA_NodeId base_data_variable_type = UA_NODEID_NUMERIC(0, UA_NS0ID_BASEDATAVARIABLETYPE);
    UA_NodeId expected = resolve(client, "MyObject/MyVariable");
    CHECK(UA_NodeId_equal(&variable->referenceTypeId, &has_component));
    CHECK(UA_NodeId_equal(&variable->typeDefinition.nodeId, &base_data_variable_type));
    CHECK(UA_NodeId_equal(&variable->nodeId.nodeId, &expected));
}

TEST(browse_empty_folder_returns_no_references) {
    UA_BrowseResponse response = browse(client, resolve(client, "myEmptyFolder"), UA_BROWSEDIRECTION_FORWARD,
                                        UA_NS0ID_HIERARCHICALREFERENCES, 0);
    CHECK(response.resultsSize == 1);
    CHECK_GOOD(response.results[0].statusCode);
    CHECK(response.results[0].referencesSize == 0);
}

TEST(browse_inverse_returns_the_parent) {
    UA_BrowseResponse response = browse(client, resolve(client, "MyObject/MyVariable"),
                                        UA_BROWSEDIRECTION_INVERSE, UA_NS0ID_HIERARCHICALREFERENCES, 0);
    CHECK(response.resultsSize == 1);
    CHECK(response.results[0].referencesSize == 1);
    CHECK(!response.results[0].references[0].isForward);
    CHECK(has_reference_named(&response, "MyObject"));
}

TEST(browse_next_follows_the_continuation_point) {
    UA_NodeId objects = UA_NODEID_NUMERIC(0, UA_NS0ID_OBJECTSFOLDER);
    UA_BrowseResponse everything =
        browse(client, objects, UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_HIERARCHICALREFERENCES, 0);
    CHECK(everything.resultsSize == 1);
    size_t expected = everything.results[0].referencesSize;
    UA_BrowseResponse first =
        browse(client, objects, UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_HIERARCHICALREFERENCES, 1);
    CHECK(first.resultsSize == 1);
    CHECK(first.results[0].referencesSize == 1);
    size_t received = 1;
    UA_ByteString continuation_point = first.results[0].continuationPoint;
    while(continuation_point.length > 0) {
        UA_BrowseNextRequest request;
        UA_BrowseNextRequest_init(&request);
        request.continuationPoints = &continuation_point;
        request.continuationPointsSize = 1;
        UA_BrowseNextResponse next = UA_Client_Service_browseNext(client, request);
        CHECK_GOOD(next.responseHeader.serviceResult);
        CHECK(next.resultsSize == 1);
        CHECK_GOOD(next.results[0].statusCode);
        CHECK(next.results[0].referencesSize == 1);
        received++;
        CHECK(received <= expected);
        continuation_point = next.results[0].continuationPoint;
    }
    CHECK(received == expected);
}

TEST(browse_unknown_node_is_rejected) {
    UA_BrowseResponse response = browse(client, UA_NODEID_STRING(ns, "DoesNotExist"), UA_BROWSEDIRECTION_FORWARD,
                                        UA_NS0ID_HIERARCHICALREFERENCES, 0);
    CHECK(response.resultsSize == 1);
    CHECK_STATUS(response.results[0].statusCode, UA_STATUSCODE_BADNODEIDUNKNOWN);
}

TEST(translate_browse_path_resolves_nested_nodes) {
    UA_NodeId state = resolve(client, "Device0001/controller/state");
    CHECK(!UA_NodeId_isNull(&state));
    UA_QualifiedName browse_name;
    CHECK_GOOD(UA_Client_readBrowseNameAttribute(client, state, &browse_name));
    CHECK(browse_name.namespaceIndex == ns);
    CHECK(string_equals(browse_name.name, "state"));
}

TEST(translate_unknown_browse_path_returns_no_match) {
    UA_BrowsePath browse_path;
    UA_BrowsePath_init(&browse_path);
    browse_path.startingNode = UA_NODEID_NUMERIC(0, UA_NS0ID_OBJECTSFOLDER);
    UA_RelativePath_parse(&browse_path.relativePath, UA_STRING("/0:DoesNotExist"));
    UA_TranslateBrowsePathsToNodeIdsRequest request;
    UA_TranslateBrowsePathsToNodeIdsRequest_init(&request);
    request.browsePaths = &browse_path;
    request.browsePathsSize = 1;
    UA_TranslateBrowsePathsToNodeIdsResponse response =
        UA_Client_Service_translateBrowsePathsToNodeIds(client, request);
    CHECK_GOOD(response.responseHeader.serviceResult);
    CHECK(response.resultsSize == 1);
    CHECK_STATUS(response.results[0].statusCode, UA_STATUSCODE_BADNOMATCH);
}

TEST(read_double_variable_updated_by_the_server) {
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/MyVariable", &value));
    CHECK(UA_Variant_hasScalarType(&value, &UA_TYPES[UA_TYPES_DOUBLE]));
    CHECK(fabs(*(UA_Double *)value.data) <= 1.0);
}

TEST(read_variable_attributes) {
    UA_NodeId node = resolve(client, "MyObject/MyVariable");
    UA_NodeClass node_class;
    UA_QualifiedName browse_name;
    UA_LocalizedText display_name;
    UA_NodeId data_type;
    UA_Int32 value_rank;
    UA_Byte access_level;
    UA_Byte user_access_level;
    CHECK_GOOD(UA_Client_readNodeClassAttribute(client, node, &node_class));
    CHECK_GOOD(UA_Client_readBrowseNameAttribute(client, node, &browse_name));
    CHECK_GOOD(UA_Client_readDisplayNameAttribute(client, node, &display_name));
    CHECK_GOOD(UA_Client_readDataTypeAttribute(client, node, &data_type));
    CHECK_GOOD(UA_Client_readValueRankAttribute(client, node, &value_rank));
    CHECK_GOOD(UA_Client_readAccessLevelAttribute(client, node, &access_level));
    CHECK_GOOD(UA_Client_readUserAccessLevelAttribute(client, node, &user_access_level));
    CHECK(node_class == UA_NODECLASS_VARIABLE);
    CHECK(browse_name.namespaceIndex == ns);
    CHECK(string_equals(browse_name.name, "MyVariable"));
    CHECK(string_equals(display_name.text, "MyVariable"));
    CHECK(UA_NodeId_equal(&data_type, &UA_TYPES[UA_TYPES_DOUBLE].typeId));
    CHECK(value_rank == UA_VALUERANK_SCALAR);
    CHECK(access_level & UA_ACCESSLEVELMASK_READ);
    CHECK(access_level & UA_ACCESSLEVELMASK_WRITE);
    CHECK(user_access_level & UA_ACCESSLEVELMASK_WRITE);
}

TEST(read_only_variable_does_not_advertise_write_access) {
    UA_Byte access_level;
    CHECK_GOOD(UA_Client_readAccessLevelAttribute(client, resolve(client, "MyObject/myuintvar"), &access_level));
    CHECK(access_level & UA_ACCESSLEVELMASK_READ);
    CHECK(!(access_level & UA_ACCESSLEVELMASK_WRITE));
}

TEST(read_uint16_variable) {
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/myuintvar", &value));
    CHECK(UA_Variant_hasScalarType(&value, &UA_TYPES[UA_TYPES_UINT16]));
    CHECK(*(UA_UInt16 *)value.data == 4);
}

TEST(read_string_property) {
    UA_Variant value;
    UA_NodeId node = resolve(client, "MyObject/myproperty");
    CHECK_GOOD(UA_Client_readValueAttribute(client, node, &value));
    CHECK(is_string(&value, "I am a property"));
    UA_BrowseResponse type =
        browse(client, node, UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_HASTYPEDEFINITION, 0);
    CHECK(has_reference_named(&type, "PropertyType"));
}

TEST(read_empty_typed_array) {
    UA_Variant value;
    UA_NodeId node = resolve(client, "MyObject/myStronglyTypedVariable");
    UA_NodeId data_type;
    UA_Int32 value_rank;
    CHECK_GOOD(UA_Client_readValueAttribute(client, node, &value));
    CHECK(UA_Variant_hasArrayType(&value, &UA_TYPES[UA_TYPES_UINT32]));
    CHECK(value.arrayLength == 0);
    CHECK_GOOD(UA_Client_readDataTypeAttribute(client, node, &data_type));
    CHECK(UA_NodeId_equal(&data_type, &UA_TYPES[UA_TYPES_UINT32].typeId));
    CHECK_GOOD(UA_Client_readValueRankAttribute(client, node, &value_rank));
    CHECK(value_rank >= UA_VALUERANK_ONE_OR_MORE_DIMENSIONS);
}

TEST(read_datetime_variable) {
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/MyDateTimeVar", &value));
    CHECK(UA_Variant_hasScalarType(&value, &UA_TYPES[UA_TYPES_DATETIME]));
}

TEST(read_instantiated_device_values) {
    UA_Variant state;
    UA_Variant sensor;
    UA_Variant device_id;
    CHECK_GOOD(read_value(client, "Device0001/controller/state", &state));
    CHECK_GOOD(read_value(client, "Device0001/sensor1", &sensor));
    CHECK_GOOD(read_value(client, "Device0001/device_id", &device_id));
    CHECK(is_string(&state, "Running"));
    CHECK(UA_Variant_hasScalarType(&sensor, &UA_TYPES[UA_TYPES_DOUBLE]));
    CHECK(*(UA_Double *)sensor.data == 1.0);
    CHECK(is_string(&device_id, "0340"));
}

TEST(read_nodes_imported_from_xml) {
    UA_Variant variable;
    UA_Variant property;
    UA_LocalizedText description;
    UA_Variant_init(&variable);
    UA_Variant_init(&property);
    CHECK_GOOD(UA_Client_readValueAttribute(client, UA_NODEID_NUMERIC(0, 30004), &variable));
    CHECK_GOOD(UA_Client_readValueAttribute(client, UA_NODEID_NUMERIC(0, 30005), &property));
    CHECK_GOOD(UA_Client_readDescriptionAttribute(client, UA_NODEID_NUMERIC(0, 30001), &description));
    CHECK(is_string(&variable, "StringValue"));
    CHECK(UA_Variant_hasScalarType(&property, &UA_TYPES[UA_TYPES_UINT32]));
    CHECK(*(UA_UInt32 *)property.data == 76);
    CHECK(string_equals(description.text, "A custom folder."));
}

TEST(read_several_nodes_in_one_request) {
    UA_ReadValueId items[3];
    for(size_t i = 0; i < 3; i++) {
        UA_ReadValueId_init(&items[i]);
        items[i].attributeId = UA_ATTRIBUTEID_VALUE;
    }
    items[0].nodeId = resolve(client, "MyObject/myuintvar");
    items[1].nodeId = UA_NODEID_STRING(ns, "DoesNotExist");
    items[2].nodeId = resolve(client, "MyObject/myproperty");
    UA_ReadRequest request;
    UA_ReadRequest_init(&request);
    request.timestampsToReturn = UA_TIMESTAMPSTORETURN_BOTH;
    request.nodesToRead = items;
    request.nodesToReadSize = 3;
    UA_ReadResponse response = UA_Client_Service_read(client, request);
    CHECK_GOOD(response.responseHeader.serviceResult);
    CHECK(response.resultsSize == 3);
    CHECK(UA_Variant_hasScalarType(&response.results[0].value, &UA_TYPES[UA_TYPES_UINT16]));
    CHECK(response.results[0].hasServerTimestamp);
    CHECK_STATUS(response.results[1].status, UA_STATUSCODE_BADNODEIDUNKNOWN);
    CHECK(is_string(&response.results[2].value, "I am a property"));
}

TEST(read_value_updated_by_the_server_carries_a_server_timestamp) {
    UA_DataValue value =
        read_attribute(client, resolve(client, "MyObject/MyVariable"), UA_ATTRIBUTEID_VALUE, NULL);
    CHECK_GOOD(value.status);
    CHECK(value.hasServerTimestamp);
    CHECK(llabs(value.serverTimestamp - UA_DateTime_now()) < 5 * 60 * UA_DATETIME_SEC);
}

TEST(read_unknown_node_is_rejected) {
    UA_Variant value;
    UA_Variant_init(&value);
    CHECK_STATUS(UA_Client_readValueAttribute(client, UA_NODEID_STRING(ns, "DoesNotExist"), &value),
                 UA_STATUSCODE_BADNODEIDUNKNOWN);
}

TEST(read_value_of_an_object_is_rejected) {
    UA_DataValue value = read_attribute(client, resolve(client, "MyObject"), UA_ATTRIBUTEID_VALUE, NULL);
    CHECK_STATUS(value.status, UA_STATUSCODE_BADATTRIBUTEIDINVALID);
}

TEST(write_double_variable) {
    UA_Double number = 0.25;
    UA_Variant value;
    UA_Variant_setScalar(&value, &number, &UA_TYPES[UA_TYPES_DOUBLE]);
    CHECK_GOOD(write_value(client, "MyObject/MyVariable", &value));
}

TEST(write_string_variable_and_read_it_back) {
    UA_Variant original;
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &original));
    CHECK_GOOD(write_string(client, "MyObject/MyStringVariable", "written by open62541"));
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &value));
    CHECK_GOOD(write_value(client, "MyObject/MyStringVariable", &original));
    CHECK(is_string(&value, "written by open62541"));
}

TEST(write_unicode_string_and_read_it_back) {
    UA_Variant original;
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &original));
    CHECK_GOOD(write_string(client, "MyObject/MyStringVariable", "blåbær ☃ 日本語"));
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &value));
    CHECK_GOOD(write_value(client, "MyObject/MyStringVariable", &original));
    CHECK(is_string(&value, "blåbær ☃ 日本語"));
}

TEST(write_empty_string_and_read_it_back) {
    UA_Variant original;
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &original));
    CHECK_GOOD(write_string(client, "MyObject/MyStringVariable", ""));
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &value));
    CHECK_GOOD(write_value(client, "MyObject/MyStringVariable", &original));
    CHECK(UA_Variant_hasScalarType(&value, &UA_TYPES[UA_TYPES_STRING]));
    CHECK(((UA_String *)value.data)->length == 0);
}

TEST(write_datetime_variable_and_read_it_back) {
    UA_DateTime written = UA_DateTime_fromUnixTime(1700000000) + 1234560;
    UA_Variant original;
    UA_Variant value;
    UA_Variant read_back;
    UA_Variant_setScalar(&value, &written, &UA_TYPES[UA_TYPES_DATETIME]);
    CHECK_GOOD(read_value(client, "MyObject/MyDateTimeVar", &original));
    CHECK_GOOD(write_value(client, "MyObject/MyDateTimeVar", &value));
    CHECK_GOOD(read_value(client, "MyObject/MyDateTimeVar", &read_back));
    CHECK_GOOD(write_value(client, "MyObject/MyDateTimeVar", &original));
    CHECK(UA_Variant_hasScalarType(&read_back, &UA_TYPES[UA_TYPES_DATETIME]));
    CHECK(*(UA_DateTime *)read_back.data == written);
}

TEST(write_array_variable_and_read_it_back) {
    UA_Double written[] = {1.5, -2.5, 3.5, 1e300};
    UA_Variant original;
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/myarrayvar", &original));
    CHECK_GOOD(write_double_array(client, "MyObject/myarrayvar", written, 4));
    CHECK_GOOD(read_value(client, "MyObject/myarrayvar", &value));
    CHECK_GOOD(write_value(client, "MyObject/myarrayvar", &original));
    CHECK(is_double_array(&value, written, 4));
}

TEST(write_large_array_spanning_several_chunks) {
    static UA_Double written[LARGE_ARRAY_LENGTH];
    for(size_t i = 0; i < LARGE_ARRAY_LENGTH; i++)
        written[i] = (UA_Double)i / 7;
    UA_Variant original;
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/myarrayvar", &original));
    CHECK_GOOD(write_double_array(client, "MyObject/myarrayvar", written, LARGE_ARRAY_LENGTH));
    CHECK_GOOD(read_value(client, "MyObject/myarrayvar", &value));
    CHECK_GOOD(write_value(client, "MyObject/myarrayvar", &original));
    CHECK(is_double_array(&value, written, LARGE_ARRAY_LENGTH));
}

TEST(read_array_with_index_range) {
    UA_Double written[] = {10, 11, 12, 13};
    UA_Variant original;
    CHECK_GOOD(read_value(client, "MyObject/myarrayvar", &original));
    CHECK_GOOD(write_double_array(client, "MyObject/myarrayvar", written, 4));
    UA_NodeId node = resolve(client, "MyObject/myarrayvar");
    UA_DataValue middle = read_attribute(client, node, UA_ATTRIBUTEID_VALUE, "1:2");
    UA_DataValue single = read_attribute(client, node, UA_ATTRIBUTEID_VALUE, "3");
    UA_DataValue outside = read_attribute(client, node, UA_ATTRIBUTEID_VALUE, "10:12");
    CHECK_GOOD(write_value(client, "MyObject/myarrayvar", &original));
    CHECK_GOOD(middle.status);
    CHECK(is_double_array(&middle.value, &written[1], 2));
    CHECK_GOOD(single.status);
    CHECK(is_double_array(&single.value, &written[3], 1));
    CHECK_STATUS(outside.status, UA_STATUSCODE_BADINDEXRANGENODATA);
}

TEST(write_array_with_index_range) {
    UA_Double written[] = {10, 11, 12, 13};
    UA_Double patch[] = {21, 22};
    UA_Double expected[] = {10, 21, 22, 13};
    UA_Variant original;
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/myarrayvar", &original));
    CHECK_GOOD(write_double_array(client, "MyObject/myarrayvar", written, 4));
    UA_WriteValue item;
    UA_WriteValue_init(&item);
    item.nodeId = resolve(client, "MyObject/myarrayvar");
    item.attributeId = UA_ATTRIBUTEID_VALUE;
    item.indexRange = UA_STRING("1:2");
    item.value.hasValue = true;
    UA_Variant_setArray(&item.value.value, patch, 2, &UA_TYPES[UA_TYPES_DOUBLE]);
    UA_WriteRequest request;
    UA_WriteRequest_init(&request);
    request.nodesToWrite = &item;
    request.nodesToWriteSize = 1;
    UA_WriteResponse response = UA_Client_Service_write(client, request);
    UA_StatusCode read_status = read_value(client, "MyObject/myarrayvar", &value);
    CHECK_GOOD(write_value(client, "MyObject/myarrayvar", &original));
    CHECK_GOOD(response.responseHeader.serviceResult);
    CHECK(response.resultsSize == 1);
    CHECK_GOOD(response.results[0]);
    CHECK_GOOD(read_status);
    CHECK(is_double_array(&value, expected, 4));
}

TEST(write_source_timestamp_and_read_it_back) {
    UA_Variant original;
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &original));
    UA_String text = UA_STRING("timestamped");
    UA_WriteValue item;
    UA_WriteValue_init(&item);
    item.nodeId = resolve(client, "MyObject/MyStringVariable");
    item.attributeId = UA_ATTRIBUTEID_VALUE;
    item.value.hasValue = true;
    item.value.hasSourceTimestamp = true;
    item.value.sourceTimestamp = UA_DateTime_fromUnixTime(1600000000);
    UA_Variant_setScalar(&item.value.value, &text, &UA_TYPES[UA_TYPES_STRING]);
    UA_WriteRequest request;
    UA_WriteRequest_init(&request);
    request.nodesToWrite = &item;
    request.nodesToWriteSize = 1;
    UA_WriteResponse response = UA_Client_Service_write(client, request);
    UA_DataValue value = read_attribute(client, item.nodeId, UA_ATTRIBUTEID_VALUE, NULL);
    CHECK_GOOD(write_value(client, "MyObject/MyStringVariable", &original));
    CHECK(response.resultsSize == 1);
    CHECK_GOOD(response.results[0]);
    CHECK(is_string(&value.value, "timestamped"));
    CHECK(value.hasSourceTimestamp);
    CHECK(value.sourceTimestamp == UA_DateTime_fromUnixTime(1600000000));
}

TEST(write_wrong_data_type_is_rejected) {
    CHECK_STATUS(write_string(client, "MyObject/MyVariable", "not a double"), UA_STATUSCODE_BADTYPEMISMATCH);
    UA_Variant value;
    CHECK_GOOD(read_value(client, "MyObject/MyVariable", &value));
    CHECK(UA_Variant_hasScalarType(&value, &UA_TYPES[UA_TYPES_DOUBLE]));
}

TEST(write_read_only_variable_is_rejected) {
    UA_UInt16 number = 5;
    UA_Variant value;
    UA_Variant read_back;
    UA_Variant_setScalar(&value, &number, &UA_TYPES[UA_TYPES_UINT16]);
    CHECK_STATUS(write_value(client, "MyObject/myuintvar", &value), UA_STATUSCODE_BADNOTWRITABLE);
    CHECK_GOOD(read_value(client, "MyObject/myuintvar", &read_back));
    CHECK(*(UA_UInt16 *)read_back.data == 4);
}

TEST(write_unknown_node_is_rejected) {
    UA_Double number = 1;
    UA_Variant value;
    UA_Variant_setScalar(&value, &number, &UA_TYPES[UA_TYPES_DOUBLE]);
    CHECK_STATUS(UA_Client_writeValueAttribute(client, UA_NODEID_STRING(ns, "DoesNotExist"), &value),
                 UA_STATUSCODE_BADNODEIDUNKNOWN);
}

TEST(call_method_returns_true_for_an_even_number) {
    UA_Int64 number = 4;
    UA_Variant input = int64_variant(&number);
    size_t output_size = 0;
    UA_Variant *output = NULL;
    CHECK_GOOD(call(client, "mymethod", 1, &input, &output_size, &output));
    CHECK(output_size == 1);
    CHECK(UA_Variant_hasScalarType(&output[0], &UA_TYPES[UA_TYPES_BOOLEAN]));
    CHECK(*(UA_Boolean *)output[0].data);
}

TEST(call_method_returns_false_for_an_odd_number) {
    UA_Int64 number = 3;
    UA_Variant input = int64_variant(&number);
    size_t output_size = 0;
    UA_Variant *output = NULL;
    CHECK_GOOD(call(client, "mymethod", 1, &input, &output_size, &output));
    CHECK(output_size == 1);
    CHECK(UA_Variant_hasScalarType(&output[0], &UA_TYPES[UA_TYPES_BOOLEAN]));
    CHECK(!*(UA_Boolean *)output[0].data);
}

TEST(call_method_with_two_arguments) {
    UA_Int64 x = -6;
    UA_Int64 y = 7000000000;
    UA_Variant input[] = {int64_variant(&x), int64_variant(&y)};
    size_t output_size = 0;
    UA_Variant *output = NULL;
    CHECK_GOOD(call(client, "multiply", 2, input, &output_size, &output));
    CHECK(output_size == 1);
    CHECK(UA_Variant_hasScalarType(&output[0], &UA_TYPES[UA_TYPES_INT64]));
    CHECK(*(UA_Int64 *)output[0].data == -42000000000);
}

TEST(call_method_with_missing_argument_is_rejected) {
    UA_Int64 x = 2;
    UA_Variant input = int64_variant(&x);
    size_t output_size = 0;
    UA_Variant *output = NULL;
    CHECK_STATUS(call(client, "multiply", 1, &input, &output_size, &output), UA_STATUSCODE_BADARGUMENTSMISSING);
}

TEST(call_method_with_too_many_arguments_is_rejected) {
    UA_Int64 x = 2;
    UA_Variant input[] = {int64_variant(&x), int64_variant(&x)};
    size_t output_size = 0;
    UA_Variant *output = NULL;
    CHECK_STATUS(call(client, "mymethod", 2, input, &output_size, &output), UA_STATUSCODE_BADTOOMANYARGUMENTS);
}

TEST(call_method_with_wrong_argument_type_is_rejected) {
    UA_String text = UA_STRING("four");
    UA_Variant input;
    UA_Variant_setScalar(&input, &text, &UA_TYPES[UA_TYPES_STRING]);
    size_t output_size = 0;
    UA_Variant *output = NULL;
    CHECK_STATUS(call(client, "mymethod", 1, &input, &output_size, &output), UA_STATUSCODE_BADINVALIDARGUMENT);
}

TEST(call_unknown_method_is_rejected) {
    size_t output_size = 0;
    UA_Variant *output = NULL;
    CHECK_STATUS(UA_Client_call(client, resolve(client, "MyObject"), UA_NODEID_STRING(ns, "DoesNotExist"), 0, NULL,
                                &output_size, &output),
                 UA_STATUSCODE_BADMETHODINVALID);
}

TEST(method_declares_its_input_and_output_arguments) {
    UA_NodeId method = resolve(client, "MyObject/multiply");
    UA_NodeClass node_class;
    UA_Boolean executable;
    UA_Variant input;
    UA_Variant output;
    CHECK_GOOD(UA_Client_readNodeClassAttribute(client, method, &node_class));
    CHECK(node_class == UA_NODECLASS_METHOD);
    CHECK_GOOD(UA_Client_readExecutableAttribute(client, method, &executable));
    CHECK(executable);
    UA_BrowseResponse properties =
        browse(client, method, UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_HASPROPERTY, 0);
    CHECK(properties.resultsSize == 1);
    CHECK(properties.results[0].referencesSize == 2);
    for(size_t i = 0; i < 2; i++) {
        const UA_ReferenceDescription *property = &properties.results[0].references[i];
        UA_Variant *target = string_equals(property->browseName.name, "InputArguments") ? &input : &output;
        UA_Variant_init(target);
        CHECK_GOOD(UA_Client_readValueAttribute(client, property->nodeId.nodeId, target));
    }
    CHECK(UA_Variant_hasArrayType(&input, &UA_TYPES[UA_TYPES_ARGUMENT]));
    CHECK(UA_Variant_hasArrayType(&output, &UA_TYPES[UA_TYPES_ARGUMENT]));
    CHECK(input.arrayLength == 2);
    CHECK(output.arrayLength == 1);
    const UA_Argument *arguments = input.data;
    CHECK(UA_NodeId_equal(&arguments[0].dataType, &UA_TYPES[UA_TYPES_INT64].typeId));
    CHECK(UA_NodeId_equal(&arguments[1].dataType, &UA_TYPES[UA_TYPES_INT64].typeId));
    CHECK(arguments[0].valueRank == UA_VALUERANK_SCALAR);
}

TEST(custom_object_type_is_a_subtype_of_base_object_type) {
    UA_BrowseResponse subtypes = browse(client, UA_NODEID_NUMERIC(0, UA_NS0ID_BASEOBJECTTYPE),
                                        UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_HASSUBTYPE, 0);
    CHECK(subtypes.resultsSize == 1);
    const UA_ReferenceDescription *device_type = NULL;
    for(size_t i = 0; i < subtypes.results[0].referencesSize; i++)
        if(string_equals(subtypes.results[0].references[i].browseName.name, "MyDevice"))
            device_type = &subtypes.results[0].references[i];
    CHECK(device_type != NULL);
    CHECK(device_type->nodeClass == UA_NODECLASS_OBJECTTYPE);
    UA_BrowseResponse members = browse(client, device_type->nodeId.nodeId, UA_BROWSEDIRECTION_FORWARD,
                                       UA_NS0ID_AGGREGATES, 0);
    CHECK(has_reference_named(&members, "sensor1"));
    CHECK(has_reference_named(&members, "device_id"));
    CHECK(has_reference_named(&members, "controller"));
}

TEST(instantiated_object_references_its_type_and_members) {
    UA_NodeId device = resolve(client, "Device0001");
    UA_BrowseResponse type = browse(client, device, UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_HASTYPEDEFINITION, 0);
    CHECK(has_reference_named(&type, "MyDevice"));
    UA_BrowseResponse members = browse(client, device, UA_BROWSEDIRECTION_FORWARD, UA_NS0ID_AGGREGATES, 0);
    CHECK(members.resultsSize == 1);
    CHECK(members.results[0].referencesSize == 3);
    CHECK(has_reference_named(&members, "sensor1"));
    CHECK(has_reference_named(&members, "device_id"));
    CHECK(has_reference_named(&members, "controller"));
}

TEST(register_nodes_returns_usable_node_ids) {
    UA_NodeId node = resolve(client, "MyObject/myuintvar");
    UA_RegisterNodesRequest request;
    UA_RegisterNodesRequest_init(&request);
    request.nodesToRegister = &node;
    request.nodesToRegisterSize = 1;
    UA_RegisterNodesResponse response = UA_Client_Service_registerNodes(client, request);
    CHECK_GOOD(response.responseHeader.serviceResult);
    CHECK(response.registeredNodeIdsSize == 1);
    UA_Variant value;
    UA_Variant_init(&value);
    CHECK_GOOD(UA_Client_readValueAttribute(client, response.registeredNodeIds[0], &value));
    CHECK(*(UA_UInt16 *)value.data == 4);
    UA_UnregisterNodesRequest unregister;
    UA_UnregisterNodesRequest_init(&unregister);
    unregister.nodesToUnregister = response.registeredNodeIds;
    unregister.nodesToUnregisterSize = 1;
    CHECK_GOOD(UA_Client_Service_unregisterNodes(client, unregister).responseHeader.serviceResult);
}

TEST(add_node_is_denied_for_an_anonymous_user) {
    UA_NodeId created;
    CHECK_STATUS(UA_Client_addObjectNode(client, UA_NODEID_STRING(ns, TEMPORARY_NODE_NAME),
                                         UA_NODEID_NUMERIC(0, UA_NS0ID_OBJECTSFOLDER),
                                         UA_NODEID_NUMERIC(0, UA_NS0ID_ORGANIZES),
                                         UA_QUALIFIEDNAME(ns, TEMPORARY_NODE_NAME),
                                         UA_NODEID_NUMERIC(0, UA_NS0ID_BASEOBJECTTYPE), UA_ObjectAttributes_default,
                                         &created),
                 UA_STATUSCODE_BADUSERACCESSDENIED);
    UA_NodeId unresolved = resolve(client, TEMPORARY_NODE_NAME);
    CHECK(UA_NodeId_isNull(&unresolved));
}

TEST(delete_node_is_denied_for_an_anonymous_user) {
    CHECK_STATUS(UA_Client_deleteNode(client, resolve(client, "myEmptyFolder"), true),
                 UA_STATUSCODE_BADUSERACCESSDENIED);
    UA_NodeId folder = resolve(client, "myEmptyFolder");
    CHECK(!UA_NodeId_isNull(&folder));
}

TEST(history_read_of_a_variable_without_history_is_rejected) {
    UA_ReadRawModifiedDetails details;
    UA_ReadRawModifiedDetails_init(&details);
    details.startTime = UA_DateTime_now() - 60 * UA_DATETIME_SEC;
    details.endTime = UA_DateTime_now();
    details.numValuesPerNode = 10;
    UA_HistoryReadValueId item;
    UA_HistoryReadValueId_init(&item);
    item.nodeId = resolve(client, "MyObject/MyVariable");
    UA_HistoryReadRequest request;
    UA_HistoryReadRequest_init(&request);
    UA_ExtensionObject_setValueNoDelete(&request.historyReadDetails, &details,
                                        &UA_TYPES[UA_TYPES_READRAWMODIFIEDDETAILS]);
    request.timestampsToReturn = UA_TIMESTAMPSTORETURN_BOTH;
    request.nodesToRead = &item;
    request.nodesToReadSize = 1;
    UA_HistoryReadResponse response = UA_Client_Service_historyRead(client, request);
    UA_StatusCode status = response.responseHeader.serviceResult;
    if(status == UA_STATUSCODE_GOOD && response.resultsSize == 1)
        status = response.results[0].statusCode;
    CHECK(UA_StatusCode_isBad(status));
}

TEST(subscription_delivers_changes_of_a_value_updated_by_the_server) {
    Notifications notifications;
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    UA_MonitoredItemCreateResult item =
        monitor(client, subscription, resolve(client, "MyObject/MyVariable"), &notifications, NULL);
    CHECK_GOOD(item.statusCode);
    run_until_count(client, &notifications.count, 5, 5000);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK(notifications.count >= 5);
    CHECK(UA_Variant_hasScalarType(&notifications.last, &UA_TYPES[UA_TYPES_DOUBLE]));
    CHECK(fabs(*(UA_Double *)notifications.last.data) <= 1.0);
}

TEST(subscription_delivers_initial_value_and_client_writes) {
    Notifications notifications;
    UA_Variant original;
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &original));
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    CHECK_GOOD(monitor(client, subscription, resolve(client, "MyObject/MyStringVariable"), &notifications, NULL)
                   .statusCode);
    run_until_count(client, &notifications.count, 1, 5000);
    CHECK(notifications.count == 1);
    CHECK(UA_Variant_hasScalarType(&notifications.last, &UA_TYPES[UA_TYPES_STRING]));
    CHECK(UA_String_equal(notifications.last.data, original.data));
    CHECK_GOOD(write_string(client, "MyObject/MyStringVariable", "seen by subscription"));
    run_until_count(client, &notifications.count, 2, 5000);
    UA_Variant seen;
    UA_Variant_copy(&notifications.last, &seen);
    CHECK_GOOD(write_value(client, "MyObject/MyStringVariable", &original));
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK(notifications.count >= 2);
    CHECK(is_string(&seen, "seen by subscription"));
}

TEST(subscription_monitors_several_items) {
    Notifications changing;
    Notifications constant;
    Notifications server_time;
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    CHECK_GOOD(monitor(client, subscription, resolve(client, "MyObject/MyVariable"), &changing, NULL).statusCode);
    CHECK_GOOD(monitor(client, subscription, resolve(client, "MyObject/myuintvar"), &constant, NULL).statusCode);
    CHECK_GOOD(monitor(client, subscription, UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER_SERVERSTATUS_CURRENTTIME),
                       &server_time, NULL)
                   .statusCode);
    run_until_count(client, &changing.count, 5, 5000);
    run_until_count(client, &server_time.count, 2, 5000);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK(changing.count >= 5);
    CHECK(constant.count == 1);
    CHECK(*(UA_UInt16 *)constant.last.data == 4);
    CHECK(server_time.count >= 2);
    CHECK(UA_Variant_hasScalarType(&server_time.last, &UA_TYPES[UA_TYPES_DATETIME]));
}

TEST(absolute_deadband_filters_small_changes) {
    Notifications notifications;
    UA_DataChangeFilter filter;
    UA_DataChangeFilter_init(&filter);
    filter.trigger = UA_DATACHANGETRIGGER_STATUSVALUE;
    filter.deadbandType = UA_DEADBANDTYPE_ABSOLUTE;
    filter.deadbandValue = 10;
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    CHECK_GOOD(
        monitor(client, subscription, resolve(client, "MyObject/MyVariable"), &notifications, &filter).statusCode);
    run_for(client, 1500);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK(notifications.count == 1);
}

TEST(disabled_publishing_stops_notifications) {
    Notifications notifications;
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    CHECK_GOOD(
        monitor(client, subscription, resolve(client, "MyObject/MyVariable"), &notifications, NULL).statusCode);
    run_until_count(client, &notifications.count, 2, 5000);
    CHECK(notifications.count >= 2);
    UA_SetPublishingModeRequest request;
    UA_SetPublishingModeRequest_init(&request);
    request.subscriptionIds = &subscription;
    request.subscriptionIdsSize = 1;
    request.publishingEnabled = false;
    UA_SetPublishingModeResponse response = UA_Client_Subscriptions_setPublishingMode(client, request);
    CHECK_GOOD(response.responseHeader.serviceResult);
    CHECK(response.resultsSize == 1);
    CHECK_GOOD(response.results[0]);
    run_for(client, 300);
    size_t count_when_disabled = notifications.count;
    run_for(client, 1000);
    size_t count_after_pause = notifications.count;
    request.publishingEnabled = true;
    CHECK_GOOD(UA_Client_Subscriptions_setPublishingMode(client, request).responseHeader.serviceResult);
    run_until_count(client, &notifications.count, count_after_pause + 2, 5000);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK(count_after_pause == count_when_disabled);
    CHECK(notifications.count >= count_after_pause + 2);
}

TEST(modify_subscription_changes_the_publishing_interval) {
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    UA_ModifySubscriptionRequest request;
    UA_ModifySubscriptionRequest_init(&request);
    request.subscriptionId = subscription;
    request.requestedPublishingInterval = 250;
    request.requestedLifetimeCount = 1000;
    request.requestedMaxKeepAliveCount = 10;
    UA_ModifySubscriptionResponse response = UA_Client_Subscriptions_modify(client, request);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK_GOOD(response.responseHeader.serviceResult);
    CHECK(response.revisedPublishingInterval == 250);
}

TEST(deleted_monitored_item_stops_notifications) {
    Notifications notifications;
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    UA_MonitoredItemCreateResult item =
        monitor(client, subscription, resolve(client, "MyObject/MyVariable"), &notifications, NULL);
    CHECK_GOOD(item.statusCode);
    run_until_count(client, &notifications.count, 2, 5000);
    CHECK(notifications.count >= 2);
    CHECK_GOOD(UA_Client_MonitoredItems_deleteSingle(client, subscription, item.monitoredItemId));
    run_for(client, 300);
    size_t count_after_delete = notifications.count;
    run_for(client, 1000);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK(notifications.count == count_after_delete);
}

TEST(monitoring_an_unknown_node_is_rejected) {
    Notifications notifications;
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    UA_MonitoredItemCreateResult item =
        monitor(client, subscription, UA_NODEID_STRING(ns, "DoesNotExist"), &notifications, NULL);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK_STATUS(item.statusCode, UA_STATUSCODE_BADNODEIDUNKNOWN);
}

TEST(deleting_an_unknown_subscription_is_rejected) {
    CHECK_STATUS(UA_Client_Subscriptions_deleteSingle(client, 987654), UA_STATUSCODE_BADSUBSCRIPTIONIDINVALID);
}

TEST(event_monitored_item_can_be_created_on_the_server_object) {
    Notifications notifications = {0};
    UA_QualifiedName message = UA_QUALIFIEDNAME(0, "Message");
    UA_QualifiedName severity = UA_QUALIFIEDNAME(0, "Severity");
    UA_SimpleAttributeOperand select[2];
    for(size_t i = 0; i < 2; i++) {
        UA_SimpleAttributeOperand_init(&select[i]);
        select[i].typeDefinitionId = UA_NODEID_NUMERIC(0, UA_NS0ID_BASEEVENTTYPE);
        select[i].attributeId = UA_ATTRIBUTEID_VALUE;
        select[i].browsePathSize = 1;
    }
    select[0].browsePath = &message;
    select[1].browsePath = &severity;
    UA_EventFilter filter;
    UA_EventFilter_init(&filter);
    filter.selectClauses = select;
    filter.selectClausesSize = 2;
    UA_MonitoredItemCreateRequest item;
    UA_MonitoredItemCreateRequest_init(&item);
    item.itemToMonitor.nodeId = UA_NODEID_NUMERIC(0, UA_NS0ID_SERVER);
    item.itemToMonitor.attributeId = UA_ATTRIBUTEID_EVENTNOTIFIER;
    item.monitoringMode = UA_MONITORINGMODE_REPORTING;
    item.requestedParameters.queueSize = 10;
    UA_ExtensionObject_setValueNoDelete(&item.requestedParameters.filter, &filter,
                                        &UA_TYPES[UA_TYPES_EVENTFILTER]);
    UA_UInt32 subscription = create_subscription(client, 100);
    CHECK(subscription != 0);
    UA_MonitoredItemCreateResult result = UA_Client_MonitoredItems_createEvent(
        client, subscription, UA_TIMESTAMPSTORETURN_BOTH, item, &notifications, on_event, NULL);
    run_for(client, 300);
    CHECK_GOOD(UA_Client_Subscriptions_deleteSingle(client, subscription));
    CHECK_GOOD(result.statusCode);
}

TEST(session_survives_an_idle_period) {
    UA_Variant value;
    run_for(client, 2000);
    CHECK_GOOD(read_value(client, "MyObject/myuintvar", &value));
}

TEST(second_session_sees_writes_of_the_first) {
    UA_Variant original;
    UA_Variant value;
    UA_Client *other = new_client();
    CHECK_GOOD(UA_Client_connect(other, server_url));
    CHECK_GOOD(read_value(client, "MyObject/MyStringVariable", &original));
    CHECK_GOOD(write_string(client, "MyObject/MyStringVariable", "shared between sessions"));
    UA_StatusCode read_status = read_value(other, "MyObject/MyStringVariable", &value);
    CHECK_GOOD(write_value(client, "MyObject/MyStringVariable", &original));
    CHECK_GOOD(UA_Client_disconnect(other));
    UA_Client_delete(other);
    CHECK_GOOD(read_status);
    CHECK(is_string(&value, "shared between sessions"));
}

TEST(client_reconnects_after_disconnect) {
    UA_Variant value;
    UA_SessionState session_state;
    CHECK_GOOD(UA_Client_disconnect(client));
    UA_Client_getState(client, NULL, &session_state, NULL);
    CHECK(session_state == UA_SESSIONSTATE_CLOSED);
    CHECK_GOOD(UA_Client_connect(client, server_url));
    UA_Client_getState(client, NULL, &session_state, NULL);
    CHECK(session_state == UA_SESSIONSTATE_ACTIVATED);
    CHECK_GOOD(read_value(client, "MyObject/myuintvar", &value));
    CHECK(*(UA_UInt16 *)value.data == 4);
}

static bool is_selected(const char *name, int selected_count, char **selected) {
    if(selected_count == 0)
        return true;
    for(int i = 0; i < selected_count; i++)
        if(strcmp(name, selected[i]) == 0)
            return true;
    return false;
}

static bool ensure_session(UA_Client *client) {
    UA_SessionState session_state;
    UA_Client_getState(client, NULL, &session_state, NULL);
    if(session_state == UA_SESSIONSTATE_ACTIVATED)
        return true;
    if(UA_Client_connect(client, server_url) != UA_STATUSCODE_GOOD)
        return false;
    UA_String uri = UA_STRING(EXAMPLE_NAMESPACE);
    return UA_Client_NamespaceGetIndex(client, &uri, &ns) == UA_STATUSCODE_GOOD;
}

static bool run_test(UA_Client *client, const Test *test) {
    current_test_failed = false;
    printf("RESULT %s ", test->name);
    if(ensure_session(client))
        test->run(client);
    else
        fail(0, "no session with %s", server_url);
    printf("%s\n", current_test_failed ? "" : "PASS");
    fflush(stdout);
    return !current_test_failed;
}

int main(int argc, char **argv) {
    if(argc < 2) {
        fprintf(stderr, "usage: %s opc.tcp://host:port/path [test name ...]\n", argv[0]);
        return 2;
    }
    server_url = argv[1];
    UA_Client *client = new_client();
    int failures = 0;
    for(size_t i = 0; i < test_count; i++)
        if(is_selected(tests[i].name, argc - 2, argv + 2) && !run_test(client, &tests[i]))
            failures++;
    UA_Client_disconnect(client);
    UA_Client_delete(client);
    return failures == 0 ? 0 : 1;
}
