LIBRARY()

SRCS(
    manager.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/data_locks/locks
)

# gn: move into parent

END()
