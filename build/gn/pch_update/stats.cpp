#include "pch_model.h"

#include "common.h"

#include <rapidjson/document.h>
#include <rapidjson/stringbuffer.h>
#include <rapidjson/writer.h>

#include <algorithm>
#include <bit>
#include <cmath>

namespace NPchUpdate {
    namespace {
        std::string StatsPath(const std::string& baseline) {
            return JoinPath(JoinPath(baseline, "pch-report"), "stats.json");
        }

        std::string ConfigKey(const TAnalysisModel& m) {
            // BaselineHash contains Ninja logs, deps and traces. Those necessarily
            // change between successful runs; only the compiler configuration is relevant here.
            TBinWriter key;
            key.Str(m.Baseline);
            key.Str(m.ArgsGn);
            const std::string compiler = RealPath(m.CompilerPath);
            key.Str(compiler);
            const auto it = std::find_if(m.InputDigests.begin(), m.InputDigests.end(),
                                         [&](const auto& entry) { return entry.first == compiler; });
            key.Str(it == m.InputDigests.end() ? DigestFile(compiler) : it->second);
            key.StrList(m.PchOnlyFlags);
            std::vector<std::string> classes;
            for (const auto& flags : m.ClassFlags) {
                TBinWriter encoded;
                encoded.StrList(flags);
                classes.push_back(HashHex(encoded.Data()));
            }
            std::sort(classes.begin(), classes.end());
            key.StrList(classes);
            return HashHex(key.Data());
        }

        struct TSample {
            uint64_t Groups = 0;
            uint64_t PchBytes = 0;
            uint64_t SourceBytes = 0;
        };

        void UseSample(const rapidjson::Value& pch, const char* kind, const std::string& run, TPchBytePrior& prior) {
            if (prior.Source == "cli" || !pch.HasMember(kind) || !pch[kind].IsObject()) { return; }
            const auto& sample = pch[kind];
            for (const char* name : {"groups", "pch_bytes", "source_bytes"}) {
                if (!sample.HasMember(name) || !sample[name].IsUint64() || !sample[name].GetUint64()) { return; }
            }
            prior = {double(sample["pch_bytes"].GetUint64()) / double(sample["source_bytes"].GetUint64()),
                     "stats:" + run};
        }
    } // namespace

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

    void ResolvePchPriors(const TAnalysisModel& model, TWorkflowConfig& cfg) {
        const std::string key = ConfigKey(model);
        if (cfg.PriorsConfigKey == key) { return; } // Keep this run's inputs frozen across resume.
        cfg.PriorsConfigKey = key;
        if (cfg.BaseBytePrior.Source != "cli") { cfg.BaseBytePrior = {DEFAULT_BASE_BYTES_PER_SOURCE_BYTE}; }
        if (cfg.DeltaBytePrior.Source != "cli") { cfg.DeltaBytePrior = {DEFAULT_DELTA_BYTES_PER_SOURCE_BYTE}; }
        if (cfg.BaseBytePrior.Source == "cli" && cfg.DeltaBytePrior.Source == "cli") { return; }

        const std::string path = StatsPath(model.Baseline);
        std::string raw;
        if (!TryReadFile(path, &raw)) { return; }
        rapidjson::Document doc;
        doc.Parse(raw.data(), raw.size());
        if (doc.HasParseError() || !doc.IsObject() || !doc.HasMember("schema") || !doc["schema"].IsUint() ||
            doc["schema"].GetUint() != 1 || !doc.HasMember("config_key") || !doc["config_key"].IsString() ||
            !doc.HasMember("run") || !doc["run"].IsString() || !doc.HasMember("pch") || !doc["pch"].IsObject()) {
            Log("ignoring invalid or unsupported " + path);
            return;
        }
        if (key != doc["config_key"].GetString()) {
            Log("ignoring " + path + ": baseline compiler configuration changed");
            return;
        }
        UseSample(doc["pch"], "base", doc["run"].GetString(), cfg.BaseBytePrior);
        UseSample(doc["pch"], "delta", doc["run"].GetString(), cfg.DeltaBytePrior);
    }

    void PublishRunStats(const TPlanSnapshot& plan, const std::string& reportDir) {
        TSample base, delta;
        const auto& groups = plan.Layout.Groups;
        for (const auto& g : groups) {
            if (!g.ActualBytes) { continue; }
            const auto* parent = g.Parent < 0 ? nullptr : &groups.at(size_t(g.Parent)).Units;
            uint64_t ownBytes = 0;
            for (int u : g.Units) {
                if (parent && std::binary_search(parent->begin(), parent->end(), u)) { continue; }
                ownBytes += uint64_t(plan.Model.Units.at(size_t(u)).SourceBytes);
            }
            if (!ownBytes) { continue; }
            auto& sample = parent ? delta : base;
            ++sample.Groups;
            sample.PchBytes += g.ActualBytes;
            sample.SourceBytes += ownBytes;
        }

        rapidjson::StringBuffer buffer;
        rapidjson::Writer<rapidjson::StringBuffer> w(buffer);
        w.StartObject();
        w.Key("schema"); w.Uint(1);
        w.Key("run"); w.String(BaseName(reportDir).c_str());
        w.Key("config_key"); w.String(plan.Config.PriorsConfigKey.c_str());
        w.Key("pch"); w.StartObject();
        auto writeSample = [&](const char* kind, const TSample& sample) {
            w.Key(kind); w.StartObject();
            w.Key("groups"); w.Uint64(sample.Groups);
            w.Key("pch_bytes"); w.Uint64(sample.PchBytes);
            w.Key("source_bytes"); w.Uint64(sample.SourceBytes);
            w.Key("bytes_per_source_byte");
            if (sample.SourceBytes) { w.Double(double(sample.PchBytes) / double(sample.SourceBytes)); }
            else { w.Null(); }
            w.EndObject();
        };
        writeSample("base", base);
        writeSample("delta", delta);
        w.EndObject(); w.EndObject();
        std::string json(buffer.GetString(), buffer.GetSize());
        json += '\n';
        WriteFile(JoinPath(reportDir, "stats.json"), json);
        WriteFile(StatsPath(plan.Model.Baseline), json); // WriteFile uses atomic rename.
    }
} // namespace NPchUpdate
