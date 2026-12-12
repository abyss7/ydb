#include "compartment.h"
#include "data_transfer.h"
#include "memory_pool.h"
#include "type_builder.h"

#include <library/cpp/yt/assert/assert.h>

// Keep weak definitions separate so GN can link either wasm_default or engine.
// Y_WEAK is a no-op on Windows (COFF).
#if defined(__GNUC__)

namespace NYdb::NWasm {

Y_WEAK TCopyGuard::~TCopyGuard()
{
    if (Compartment_ != nullptr && CopiedOffset_ != 0) {
        try {
            Compartment_->FreeBytes(CopiedOffset_);
        } catch (...) {
            // FreeBytes may throw; never throw from dtor.
        }
    }
}

Y_WEAK TWebAssemblyMemoryPool::~TWebAssemblyMemoryPool()
{
    try {
        Clear();
    } catch (...) {
        // FreeBytes may throw; never throw from dtor.
    }
}

Y_WEAK TWebAssemblyRuntimeType GetTypeId(
    bool /*intrinsic*/,
    EWebAssemblyValueType /*returnType*/,
    TRange<EWebAssemblyValueType> /*argumentTypes*/)
{
    YT_UNIMPLEMENTED();
}

} // namespace NYdb::NWasm

#endif
