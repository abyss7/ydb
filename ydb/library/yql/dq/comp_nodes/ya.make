YQL_LIBRARY()

SRCS()

# TODO: Migrate all dependents to explicit llvm16/no_llvm and remove this peerdir
PEERDIR(
    ydb/library/yql/dq/comp_nodes/llvm16
)

SRCS(
    dq_block_hash_join.h  # gn: slot dq_codegen
    dq_hash_combine.h  # gn: slot dq_codegen
    dq_hash_combine_layout.h  # gn: slot dq_codegen
    dq_join_common.h  # gn: slot dq_codegen
    dq_program_builder.h  # gn: slot dq_codegen
    dq_scalar_hash_join.h  # gn: slot dq_codegen
    dq_watermark_generator.h  # gn: slot dq_codegen
    type_utils.h  # gn: slot dq_codegen
    yql_common_dq_factory.h  # gn: slot dq_codegen
)

# gn: slot dq_codegen follows minikql_codegen

END()

RECURSE(
    llvm16
    no_llvm
    hash_join_utils
    operator_memory_quota
)

RECURSE_FOR_TESTS(
    ut
)

IF (NOT OS_WINDOWS)
    RECURSE_FOR_TESTS(
        ut/hash_combine_perf
    )
ENDIF()
