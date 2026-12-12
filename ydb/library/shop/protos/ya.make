PROTO_LIBRARY()
PROTOC_FATAL_WARNINGS()

SRCS(
    shop.proto
)

EXCLUDE_TAGS(GO_PROTO)

# gn: move into parent

END()
