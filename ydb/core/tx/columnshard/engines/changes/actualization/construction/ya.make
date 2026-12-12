LIBRARY()

SRCS(
    context.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/engines/changes/abstract
)

# gn: into ydb/core/tx/columnshard/engines

END()
