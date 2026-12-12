LIBRARY()

SRCS(
    GLOBAL normalizer.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/normalizer/abstract
)

# gn: move into parent

END()
