YQL_LIBRARY()

SRCS(
    udf_modules.cpp
)

# gn: peerdir ydb/core/formats/arrow ydb/core/mind:tenant_node_enumeration
PEERDIR(
    ydb/core/kqp/runtime
    ydb/core/sys_view/common
    ydb/library/actors/core
    ydb/library/query_actor
)

END()
