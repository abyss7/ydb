LIBRARY()

PEERDIR(
    library/cpp/getopt
    library/cpp/deprecated/enum_codegen
)

SRCS(
    netaddr.cpp
    session_config.cpp
)

# gn: move into parent

END()
