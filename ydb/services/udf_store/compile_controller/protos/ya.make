PROTO_LIBRARY()
PROTOC_FATAL_WARNINGS()

SRCS(
    compile_controller.proto
)

EXCLUDE_TAGS(GO_PROTO)

# gn: move into parent

END()
