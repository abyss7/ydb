LIBRARY()

SRCS(
    controller.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/engines/changes/abstract
)

# gn: move into parent

END()
