LIBRARY()

SRCS(
    compartment.h  # gn: slot wasm self
    data_transfer.h  # gn: slot wasm self
    function.h  # gn: slot wasm self
    memory_pool.h  # gn: slot wasm self
    type_builder.h  # gn: slot wasm self
    bytecode.cpp
    compartment.cpp  # gn: default provider wasm
    data_transfer.cpp
    function.cpp  # gn: default provider wasm
    memory_pool.cpp
    stubs.cpp  # gn: default provider wasm
    type_builder.cpp
)

PEERDIR(
    library/cpp/yt/assert
    library/cpp/yt/error
    library/cpp/yt/memory
    library/cpp/yt/misc
    util
)

END()
