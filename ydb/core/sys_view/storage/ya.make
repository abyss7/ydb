YQL_LIBRARY()

SRCS(
    groups.h
    groups.cpp
    pdisks.h
    pdisks.cpp
    storage_pools.h
    storage_pools.cpp
    storage_stats.h
    storage_stats.cpp
    vslots.h
    vslots.cpp
)

# gn: peerdir ydb/core/formats/arrow ydb/core/mind:tenant_node_enumeration
PEERDIR(
    ydb/library/actors/core
    ydb/core/base
    ydb/core/kqp/runtime
    ydb/core/sys_view/common
)

END()
