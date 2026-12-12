LIBRARY()

SRCS(
    GLOBAL version.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/normalizer/abstract
)

# gn: move into parent

END()
