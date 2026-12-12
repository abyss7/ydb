LIBRARY()

SRCS(
    store.cpp
)

PEERDIR(
    ydb/core/tx/schemeshard/olap/layout
    ydb/core/protos
)

# gn: into ydb/core/tx/schemeshard

END()
