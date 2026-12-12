LIBRARY()

SRCS(
    event.cpp
)

PEERDIR(
)

GENERATE_ENUM_SERIALIZATION(event.h)

# gn: move into parent

END()
