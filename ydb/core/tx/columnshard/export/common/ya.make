LIBRARY()

SRCS(
    identifier.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/export/protos
    ydb/library/conclusion
    ydb/core/protos
)

# gn: move into parent

END()
