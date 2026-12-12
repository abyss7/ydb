YQL_LIBRARY()

SRCS(
    nodes.h
    nodes.cpp
)

PEERDIR(
    ydb/library/actors/core
    ydb/core/base
    ydb/core/kqp/runtime
    ydb/core/sys_view/common
)

# gn: move into parent
# gn: peerdir ydb/core/formats/arrow ydb/core/mind:tenant_node_enumeration

END()
