LIBRARY()

SRCS(
    abstract.cpp
    context.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/engines/scheme/versions
)

# gn: move into parent

END()
