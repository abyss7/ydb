PROTO_LIBRARY()
PROTOC_FATAL_WARNINGS()

SRCS(
    mvp.proto
)

EXCLUDE_TAGS(GO_PROTO)

# gn: move into parent

END()
