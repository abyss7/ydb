LIBRARY()

SRCS(
    batch_slice.cpp
    chunks.cpp
    column_info.cpp
    settings.cpp  # gn: settings
    blob_info.cpp
    chunk_meta.cpp
)

PEERDIR(
    contrib/libs/apache/arrow
    ydb/core/tx/columnshard/splitter/abstract
    ydb/core/tx/columnshard/engines/scheme
    ydb/core/formats/arrow/splitter
)

# gn: settings headers settings.h

END()

RECURSE_FOR_TESTS(
    ut
)
