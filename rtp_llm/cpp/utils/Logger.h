/*
 * Copyright (c) 2022-2023, NVIDIA CORPORATION.  All rights reserved.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#pragma once

#include <atomic>
#include <chrono>
#include <cstdint>
#include <exception>
#include <cstdlib>
#include <iomanip>
#include <map>
#include <pthread.h>
#include <string>
#include <string_view>
#include <unistd.h>
#include <stdint.h>

#include "alog/Appender.h"
#include "alog/Logger.h"
#include "autil/EnvUtil.h"
#include "autil/TimeUtility.h"

#include "rtp_llm/cpp/utils/Exception.h"
#include "rtp_llm/cpp/utils/StringUtil.h"

namespace rtp_llm {

bool initLogger(std::string log_file_path = "");

class Logger {
public:
    Logger(const std::string& submodule_name);

    Logger(Logger const&)         = delete;
    void operator=(Logger const&) = delete;

    static Logger& getEngineLogger() {
        static Logger engine_logger_("engine");
        return engine_logger_;
    }

    static Logger& getAccessLogger() {
        static Logger access_logger_("access");
        return access_logger_;
    }

    static Logger& getQueryAccessLogger() {
        static Logger query_access_logger_("query_access");
        return query_access_logger_;
    }

    static Logger& getStackTraceLogger() {
        static Logger stack_trace_logger_("stack_trace");
        return stack_trace_logger_;
    }

    // File, layout, level and flush policy are owned by alog.conf. Keep this
    // non-inheriting logger independent of USE_CONSOLE_APPENDER / LOG_LEVEL.
    static alog::Logger* getBatchScheduleLogger() {
        static auto* logger = alog::Logger::getLogger("batch_schedule", false);
        return logger;
    }

    void setBaseLevel(const uint32_t base_level);

    // Update all existing and future loggers in this process after SCR restore.
    // Publication is atomic with respect to concurrent prefix readers.
    static void refreshRuntimeIdentity(const std::string& ip);

    template<typename... Args>
    void log(uint32_t         level,
             std::string_view file,
             int              line,
             std::string_view func,
             std::string_view format,
             const Args&... args) noexcept try {
        auto fmt = isTraceMode() ? getTracePrefix() : getPrefix(file, line, func);
        fmt.append(format);
        std::string logstr = rtp_llm::fmtstr(fmt, args...);
        logger_->log(level, "%s", logstr.c_str());
        tryFlush(level);
    } catch (...) {}

    template<typename... Args>
    void log_access(uint32_t level, std::string_view format, const Args&... args) noexcept try {
        if (disable_access_log_) {
            return;
        }
        std::string logstr = rtp_llm::fmtstr(std::string(format), args...);
        logger_->log(level, "%s", logstr.c_str());
        tryFlush(level);
    } catch (...) {}

    void log(std::exception const& ex, uint32_t level = alog::LOG_LEVEL_ERROR) noexcept try {
        log(level,
            __FILE__,
            __LINE__,
            __PRETTY_FUNCTION__,
            "%s: %s",
            RTPException::demangle(typeid(ex).name()).c_str(),
            ex.what());
    } catch (...) {}

    void setRank(int32_t rank) {
        rank_ = rank;
    }

    bool isDebugMode() {
        return base_log_level_ >= alog::LOG_LEVEL_DEBUG;
    }

    bool isTraceMode() {
        return base_log_level_ >= alog::LOG_LEVEL_TRACE1;
    }

    void flush() noexcept try {
        fflush(stdout);
        fflush(stderr);
        logger_->flush();
    } catch (...) {}

    bool isLevelEnabled(int32_t level) {
        return logger_->isLevelEnabled(level);
    }

private:
    void tryFlush(int32_t level) {
        if (base_log_level_ >= alog::LOG_LEVEL_DEBUG || level <= alog::LOG_LEVEL_ERROR) {
            flush();
        }
    }

    uint32_t getLevelfromstr(const char* s);

    std::string runtimeIp() const;

    std::string getPrefix(std::string_view file, int line, std::string_view func) {
        auto prefix = "[RANK " + std::to_string(rank_) + "][" + runtimeIp() + "][";
        prefix.append(file).append(":").append(std::to_string(line)).append("][").append(func).append("] ");
        return prefix;
    }

    std::string getTracePrefix() {
        return "[RANK " + std::to_string(rank_) + "][" + runtimeIp() + "] ";
    }

    const std::string& getLevelName(const uint32_t level) {
        return level_name_.at(level);
    }

private:
    alog::Logger*          logger_;
    alog::FileAppender*    file_appender_;
    alog::ConsoleAppender* console_appender_;

    uint32_t                                          base_log_level_ = alog::LOG_LEVEL_INFO;
    const std::map<const uint32_t, const std::string> level_name_     = {{alog::LOG_LEVEL_TRACE1, "TRACE"},
                                                                         {alog::LOG_LEVEL_DEBUG, "DEBUG"},
                                                                         {alog::LOG_LEVEL_INFO, "INFO"},
                                                                         {alog::LOG_LEVEL_WARN, "WARNING"},
                                                                         {alog::LOG_LEVEL_ERROR, "ERROR"}};

    const bool  disable_access_log_ = autil::EnvUtil::getEnv("DISABLE_ACCESS_LOG", 0) == 1;
    int32_t     rank_               = 0;
    std::string ip_;
};

}  // namespace rtp_llm

#define RTP_LLM_LOG_GUARD(...)                                                                                         \
    try {                                                                                                              \
        __VA_ARGS__                                                                                                    \
    } catch (...) {}

#define RTP_LLM_INTERVAL_LOG(logInterval, level, format, args...)                                                      \
    do {                                                                                                               \
        static int64_t logTimestamp;                                                                                   \
        const int64_t  now        = autil::TimeUtility::currentTimeInSeconds();                                         \
        bool           should_log = false;                                                                             \
        RTP_LLM_LOG_GUARD(should_log = now - logTimestamp > (logInterval);)                                             \
        if (should_log) {                                                                                              \
            RTP_LLM_LOG(alog::LOG_LEVEL_##level, format, ##args);                                                       \
            logTimestamp = now;                                                                                        \
        }                                                                                                              \
    } while (0)

#define RTP_LLM_LOG_TO(get_logger, level, ...)                                                                         \
    do {                                                                                                               \
        auto& logger = rtp_llm::Logger::get_logger();                                                                  \
        RTP_LLM_LOG_GUARD(if (logger.isLevelEnabled(level)) {                                                           \
            logger.log(level, __FILE__, __LINE__, __PRETTY_FUNCTION__, __VA_ARGS__);                                   \
        })                                                                                                             \
    } while (0)

#define RTP_LLM_LOG_EXCEPTION_TO(get_logger, ...)                                                                     \
    do {                                                                                                               \
        auto& log_target = rtp_llm::Logger::get_logger();                                                              \
        RTP_LLM_LOG_GUARD(log_target.log(__VA_ARGS__);)                                                                 \
    } while (0)

#define RTP_LLM_LOG(level, ...) RTP_LLM_LOG_TO(getEngineLogger, level, __VA_ARGS__)
#define RTP_LLM_LOG_TRACE(...) RTP_LLM_LOG(alog::LOG_LEVEL_TRACE1, __VA_ARGS__)
#define RTP_LLM_LOG_DEBUG(...) RTP_LLM_LOG(alog::LOG_LEVEL_DEBUG, __VA_ARGS__)
#define RTP_LLM_LOG_INFO(...) RTP_LLM_LOG(alog::LOG_LEVEL_INFO, __VA_ARGS__)
#define RTP_LLM_LOG_WARNING(...) RTP_LLM_LOG(alog::LOG_LEVEL_WARN, __VA_ARGS__)
#define RTP_LLM_LOG_ERROR(...) RTP_LLM_LOG(alog::LOG_LEVEL_ERROR, __VA_ARGS__)
#define RTP_LLM_LOG_EXCEPTION(...) RTP_LLM_LOG_EXCEPTION_TO(getEngineLogger, __VA_ARGS__)

#define RTP_LLM_INTERVAL_LOG_WARNING(seconds, ...)                                                                     \
    do {                                                                                                               \
        try {                                                                                                          \
            static std::atomic<int64_t> next_log_us{0};                                                                 \
            const auto elapsed = std::chrono::steady_clock::now().time_since_epoch();                                  \
            const auto now     = std::chrono::duration_cast<std::chrono::microseconds>(elapsed).count();               \
            auto next = next_log_us.load(std::memory_order_relaxed);                                                    \
            if (now >= next                                                                                            \
                && next_log_us.compare_exchange_strong(                                                                \
                    next, now + int64_t(seconds) * 1000000, std::memory_order_relaxed)) {                               \
                RTP_LLM_LOG_WARNING(__VA_ARGS__);                                                                      \
            }                                                                                                          \
        } catch (...) {}                                                                                               \
    } while (false)

#define RTP_LLM_ACCESS_LOG(level, ...)                                                                                 \
    do {                                                                                                               \
        auto& logger = rtp_llm::Logger::getAccessLogger();                                                             \
        RTP_LLM_LOG_GUARD(if (logger.isLevelEnabled(level)) {                                                           \
            logger.log_access(level, __VA_ARGS__);                                                                     \
        })                                                                                                             \
    } while (0)

#define RTP_LLM_ACCESS_LOG_TRACE(...) RTP_LLM_ACCESS_LOG(alog::LOG_LEVEL_TRACE1, __VA_ARGS__)
#define RTP_LLM_ACCESS_LOG_DEBUG(...) RTP_LLM_ACCESS_LOG(alog::LOG_LEVEL_DEBUG, __VA_ARGS__)
#define RTP_LLM_ACCESS_LOG_INFO(...) RTP_LLM_ACCESS_LOG(alog::LOG_LEVEL_INFO, __VA_ARGS__)
#define RTP_LLM_ACCESS_LOG_WARNING(...) RTP_LLM_ACCESS_LOG(alog::LOG_LEVEL_WARN, __VA_ARGS__)
#define RTP_LLM_ACCESS_LOG_ERROR(...) RTP_LLM_ACCESS_LOG(alog::LOG_LEVEL_ERROR, __VA_ARGS__)
#define RTP_LLM_ACCESS_LOG_EXCEPTION(...) RTP_LLM_LOG_EXCEPTION_TO(getAccessLogger, __VA_ARGS__)

// message is a serialized JSON object, not a printf format string.
// Preserve the complete message without alog.max_msg_len truncation.
#define RTP_LLM_BATCH_SCHEDULE_LOG(level, message)                                                                     \
    do {                                                                                                               \
        auto* batch_logger = rtp_llm::Logger::getBatchScheduleLogger();                                                \
        RTP_LLM_LOG_GUARD(const auto batch_level = (level);                                                            \
                          if (batch_logger->isLevelEnabled(batch_level)) {                                             \
                              batch_logger->logBinaryMessage(batch_level, message);                                   \
                          })                                                                                           \
    } while (0)

#define RTP_LLM_BATCH_SCHEDULE_LOG_INFO(message) RTP_LLM_BATCH_SCHEDULE_LOG(alog::LOG_LEVEL_INFO, message)

#define RTP_LLM_QUERY_ACCESS_LOG(level, ...)                                                                           \
    do {                                                                                                               \
        auto& logger = rtp_llm::Logger::getQueryAccessLogger();                                                        \
        RTP_LLM_LOG_GUARD(logger.log(level, __FILE__, __LINE__, __PRETTY_FUNCTION__, __VA_ARGS__);)                     \
    } while (0)
#define RTP_LLM_QUERY_ACCESS_LOG_TRACE(...) RTP_LLM_QUERY_ACCESS_LOG(alog::LOG_LEVEL_TRACE1, __VA_ARGS__)
#define RTP_LLM_QUERY_ACCESS_LOG_DEBUG(...) RTP_LLM_QUERY_ACCESS_LOG(alog::LOG_LEVEL_DEBUG, __VA_ARGS__)
#define RTP_LLM_QUERY_ACCESS_LOG_INFO(...) RTP_LLM_QUERY_ACCESS_LOG(alog::LOG_LEVEL_INFO, __VA_ARGS__)
#define RTP_LLM_QUERY_ACCESS_LOG_WARNING(...) RTP_LLM_QUERY_ACCESS_LOG(alog::LOG_LEVEL_WARN, __VA_ARGS__)
#define RTP_LLM_QUERY_ACCESS_LOG_ERROR(...) RTP_LLM_QUERY_ACCESS_LOG(alog::LOG_LEVEL_ERROR, __VA_ARGS__)
#define RTP_LLM_QUERY_ACCESS_LOG_EXCEPTION(...) RTP_LLM_LOG_EXCEPTION_TO(getQueryAccessLogger, __VA_ARGS__)

#define RTP_LLM_STACKTRACE_LOG(level, ...) RTP_LLM_LOG_TO(getStackTraceLogger, level, __VA_ARGS__)

#define RTP_LLM_STACKTRACE_LOG_TRACE(...) RTP_LLM_STACKTRACE_LOG(alog::LOG_LEVEL_TRACE1, __VA_ARGS__)
#define RTP_LLM_STACKTRACE_LOG_DEBUG(...) RTP_LLM_STACKTRACE_LOG(alog::LOG_LEVEL_DEBUG, __VA_ARGS__)
#define RTP_LLM_STACKTRACE_LOG_INFO(...) RTP_LLM_STACKTRACE_LOG(alog::LOG_LEVEL_INFO, __VA_ARGS__)
#define RTP_LLM_STACKTRACE_LOG_WARNING(...) RTP_LLM_STACKTRACE_LOG(alog::LOG_LEVEL_WARN, __VA_ARGS__)
#define RTP_LLM_STACKTRACE_LOG_ERROR(...) RTP_LLM_STACKTRACE_LOG(alog::LOG_LEVEL_ERROR, __VA_ARGS__)
#define RTP_LLM_STACKTRACE_LOG_EXCEPTION(...) RTP_LLM_LOG_EXCEPTION_TO(getStackTraceLogger, __VA_ARGS__)
