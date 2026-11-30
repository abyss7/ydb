#include "workflow.h"

#include "common.h"

#include <bit>
#include <cmath>

namespace NPchUpdate {
    void WritePchPriors(TBinWriter& out, const TWorkflowConfig& cfg) {
        for (const auto* prior : {&cfg.BaseBytePrior, &cfg.DeltaBytePrior}) {
            out.U64(std::bit_cast<uint64_t>(prior->Value));
            out.Str(prior->Source);
        }
        out.Str(cfg.PriorsConfigKey);
    }

    void ReadPchPriors(TBinReader& in, TWorkflowConfig& cfg) {
        for (auto* prior : {&cfg.BaseBytePrior, &cfg.DeltaBytePrior}) {
            prior->Value = std::bit_cast<double>(in.U64());
            if (!std::isfinite(prior->Value) || prior->Value <= 0) { Fail("invalid persisted PCH byte prior"); }
            prior->Source = in.Str();
        }
        cfg.PriorsConfigKey = in.Str();
    }
} // namespace NPchUpdate
