LIBRARY()

SRCS(
    sessions.cpp  # gn: into ydb/core/tx/columnshard
    shared_blobs.cpp  # gn: shared_blobs
)

PEERDIR(
    ydb/core/tx/columnshard/data_sharing/source/session
    ydb/core/tx/columnshard/data_sharing/destination/session
)

# gn: shared_blobs headers shared_blobs.h

END()
