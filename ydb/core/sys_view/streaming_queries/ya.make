YQL_LIBRARY()

SRCS(
    streaming_queries.cpp
)

PEERDIR(
    library/cpp/protobuf/json
    ydb/core/kqp/common/events
    ydb/core/kqp/gateway/behaviour/streaming_query/common
    ydb/core/kqp/runtime
    ydb/services/workload_manager/actors
    ydb/core/sys_view/common
    ydb/library/actors/core
    ydb/library/query_actor
)

# gn: move into parent
# gn: peerdir ydb/core/formats/arrow ydb/core/mind:tenant_node_enumeration

END()
