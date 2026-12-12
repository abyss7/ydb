YQL_LIBRARY()

SRCS(
    update.cpp
)

PEERDIR(
    ydb/core/tx/schemeshard/olap/operations/alter/abstract
)

# gn: into ydb/core/tx/schemeshard

END()
