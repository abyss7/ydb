YQL_LIBRARY()

SRCS(
    resource_pool_classifiers.h
    resource_pool_classifiers.cpp
)

PEERDIR(
    ydb/library/actors/core
    ydb/core/base
    ydb/core/kqp/runtime
    ydb/core/sys_view/common
)

# gn: move into parent
# gn: peerdir ydb/core/formats/arrow ydb/core/mind:tenant_node_enumeration ydb/library/yql/dq/actors ydb/library/yql/public/ydb_issue
# gn: peerdir ydb/services/workload_manager/actors:scheme_actors

END()
