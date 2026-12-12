LIBRARY()

PEERDIR(
    library/cpp/json/common
)

SRCS(
    parser.rl6
    unescape.cpp
)

# gn: move into parent

END()
