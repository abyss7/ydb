#include "meta.h"

#include <ydb/core/tx/columnshard/engines/scheme/index_info.h>

namespace NKikimr::NOlap {

std::vector<std::shared_ptr<NIndexes::TSkipIndex>> TIndexInfo::FindSkipIndexes(
    const NIndexes::NRequest::TOriginalDataAddress& originalDataAddress, const NArrow::NSSA::TIndexCheckOperation& op) const {
    std::vector<std::shared_ptr<NIndexes::TSkipIndex>> result;
    for (auto&& [_, i] : Indexes) {
        if (!i->IsSkipIndex()) {
            continue;
        }
        auto skipIndex = std::static_pointer_cast<NIndexes::TSkipIndex>(i.GetObjectPtrVerified());
        if (skipIndex->IsAppropriateFor(originalDataAddress, op)) {
            result.emplace_back(skipIndex);
        }
    }
    return result;
}

}   // namespace NKikimr::NOlap
