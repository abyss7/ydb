LIBRARY()

SRCS(
    table.cpp
)

PEERDIR(
    ydb/core/protos
    ydb/core/tablet_flat
)

# gn: into ydb/core/tx/schemeshard

END()
