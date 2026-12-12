LIBRARY()

SRCS(
    adapter.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/bg_tasks/templates
)

# gn: move into parent

END()
