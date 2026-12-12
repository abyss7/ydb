PROTO_LIBRARY()
PROTOC_FATAL_WARNINGS()

SUBSCRIBER(g:kikimr)

SRCS(
    data.proto
)

EXCLUDE_TAGS(GO_PROTO)

# gn: move into parent

END()
