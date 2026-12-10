#include <gtest/gtest.h>

#include <stdexcept>

#include "rtp_llm/cpp/cache/block_tree_cache/diagnostic/CacheDiagnostics.h"

TEST(CacheDiagnosticsTest, ContainsLogExceptionsAndPreservesCheckFailures) {
    static const rtp_llm::CacheDiagnosticSink sink{
        [](rtp_llm::CacheLogLevel level) {
            if (level == rtp_llm::CacheLogLevel::Error) {
                throw std::runtime_error("level check failed");
            }
            return true;
        },
        [](rtp_llm::CacheLogLevel, const char*, int, const char*, const char*) {
            throw std::runtime_error("write failed");
        },
        [](const char*, int, const char*) { throw std::runtime_error("check failed"); },
    };
    rtp_llm::setCacheDiagnosticSink(sink);

    int  attempts = 0;
    auto message  = [&]() -> const char* {
        ++attempts;
        throw std::runtime_error("message failed");
    };

    EXPECT_NO_THROW(BTC_LOG_ERROR("%s", message()));
    EXPECT_EQ(attempts, 0);
    EXPECT_NO_THROW(BTC_LOG_WARNING("%s", message()));
    EXPECT_EQ(attempts, 1);
    EXPECT_NO_THROW(BTC_LOG_WARNING("ready to write"));
    EXPECT_THROW(BTC_CHECK(false), std::runtime_error);
}
