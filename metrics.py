import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from prometheus_client.core import REGISTRY, GaugeMetricFamily, CounterMetricFamily
from prometheus_client.registry import Collector
from prometheus_client.twisted import MetricsResource
from pymongo import MongoClient
from twisted.internet import reactor
from twisted.web.resource import Resource
from twisted.web.server import Site

load_dotenv()

# Set up logging
loglevel = os.getenv("LOGGING_LEVEL", "info").upper()
logformat = os.getenv("LOGGING_FORMAT", "%(asctime)s - %(levelname)s - %(message)s")
logging.basicConfig(format=logformat, level=loglevel)
logger = logging.getLogger(__name__)
logger.debug("Set log level to %s", logging.getLevelName(logger.getEffectiveLevel()))

# Transaction contexts of user-driven chat requests. Title generation,
# summarization, memory and image generation run in the background and are
# left out of the usage window metrics. A stopped turn is recorded as
# "incomplete" up to LibreChat v0.8.7 and as "abort" from v0.8.8, which also
# records subagent calls separately as "subagent".
CHAT_CONTEXTS = ["message", "incomplete", "abort", "subagent"]

# Messages that failed. A request rejected before generation (e.g. no credits
# left) is flagged with error: true. The agents flow, which recent LibreChat
# versions use for every endpoint, stores a failure during generation as an
# error content part instead, with error: false.
ERROR_MESSAGE = {"$or": [{"error": True}, {"content.type": "error"}]}
NOT_ERROR_MESSAGE = {"error": {"$ne": True}, "content.type": {"$ne": "error"}}

# Temporary chats are flagged with isTemporary from LibreChat v0.8.6. Before
# that, an expiry date marked them; from v0.8.8 regular chats can expire too.
TEMPORARY_CONVERSATION = {"$or": [
    {"isTemporary": True},
    {"isTemporary": {"$exists": False}, "expiredAt": {"$ne": None}},
]}

# MCP tools are named <tool>_mcp_<server>; LibreChat takes the last part as the server.
MCP_DELIMITER = "_mcp_"

# A balance is "low" below this share of the user's refill amount.
LOW_BALANCE_FRACTION = 0.1

# Collections counted as-is by the feature metrics: (metric, collection, help).
FEATURE_COUNTS = [
    ("librechat_memory_entries_total", "memoryentries", "Number of memory entries saved for users"),
    ("librechat_skills_total", "skills", "Number of skills"),
    ("librechat_chat_projects_total", "chatprojects", "Number of chat projects"),
    ("librechat_shared_links_total", "sharedlinks", "Number of shared conversation links"),
    ("librechat_mcp_servers_total", "mcpservers", "Number of MCP servers added in LibreChat (not librechat.yaml)"),
    ("librechat_agent_api_keys_total", "agentapikeys", "Number of agent API keys"),
]


def rejection_reason(text):
    """Return the type LibreChat records for a rejected request, or "other"."""
    try:
        reason = json.loads(text).get("type")
    except (TypeError, ValueError, AttributeError):
        return "other"
    return reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z_]{1,40}", reason) else "other"


class LibreChatMetricsCollector(Collector):
    """
    A custom Prometheus collector that gathers metrics from the LibreChat MongoDB database.
    """

    def __init__(self, mongodb_uri, cache_ttl=60):
        """
        Initialize the MongoDB client and set up initial state.

        Args:
            mongodb_uri: MongoDB connection URI
            cache_ttl: Cache time-to-live in seconds (default: 60)
        """
        self.client = MongoClient(mongodb_uri)
        self.db = self.client[os.getenv("MONGODB_DATABASE", "LibreChat")]
        self.messages_collection = self.db["messages"]

        # Cache configuration
        self.cache_enabled = os.getenv("METRICS_CACHE_ENABLED", "true").lower() == "true"
        self.cache_ttl = cache_ttl
        self._metrics_cache = None
        self._cache_timestamp = None
        self._cache_lock = threading.Lock()
        self._rating_cache = None
        self._tool_cache = None

        # Background collection thread
        self._collection_thread = None
        self._stop_collection = threading.Event()

        # Metric group configurations - allow users to disable expensive metric groups
        # All metrics are enabled by default for backward compatibility
        self.enable_basic_metrics = os.getenv("ENABLE_BASIC_METRICS", "true").lower() == "true"
        self.enable_token_metrics = os.getenv("ENABLE_TOKEN_METRICS", "true").lower() == "true"
        self.enable_user_metrics = os.getenv("ENABLE_USER_METRICS", "true").lower() == "true"
        self.enable_model_metrics = os.getenv("ENABLE_MODEL_METRICS", "true").lower() == "true"
        self.enable_time_window_metrics = os.getenv("ENABLE_TIME_WINDOW_METRICS", "true").lower() == "true"
        self.enable_rating_metrics = os.getenv("ENABLE_RATING_METRICS", "true").lower() == "true"
        self.enable_tool_metrics = os.getenv("ENABLE_TOOL_METRICS", "true").lower() == "true"
        self.enable_file_metrics = os.getenv("ENABLE_FILE_METRICS", "true").lower() == "true"
        self.enable_usage_window_metrics = os.getenv("ENABLE_USAGE_WINDOW_METRICS", "true").lower() == "true"
        self.enable_balance_metrics = os.getenv("ENABLE_BALANCE_METRICS", "true").lower() == "true"
        self.enable_feature_metrics = os.getenv("ENABLE_FEATURE_METRICS", "true").lower() == "true"

        # Rolling windows for the usage window metrics. They scan up to the longest
        # window, so they and the feature metrics are recomputed at most every
        # USAGE_METRICS_TTL seconds.
        self.usage_windows = self._parse_usage_windows(os.getenv("USAGE_WINDOWS", "1d,7d,30d"))
        self.usage_metrics_ttl = int(os.getenv("USAGE_METRICS_TTL", "900"))
        self._slow_caches = {}  # metric group -> (timestamp, metrics)

        # Models whose name matches this regex count as "external" (run by a third
        # party), all others as "local". Unset: models stay unclassified.
        self.external_model_regex = None
        external_pattern = os.getenv("EXTERNAL_MODEL_REGEX", "")
        if external_pattern:
            try:
                self.external_model_regex = re.compile(external_pattern, re.IGNORECASE)
            except re.error as e:
                logger.warning(
                    "Invalid EXTERNAL_MODEL_REGEX %r (%s); models stay unclassified", external_pattern, e
                )

        logger.info("Metric groups configuration:")
        logger.info("  Basic metrics: %s", self.enable_basic_metrics)
        logger.info("  Token metrics: %s", self.enable_token_metrics)
        logger.info("  User metrics: %s", self.enable_user_metrics)
        logger.info("  Model metrics: %s", self.enable_model_metrics)
        logger.info("  Time window metrics (5m): %s", self.enable_time_window_metrics)
        logger.info("  Rating metrics: %s", self.enable_rating_metrics)
        logger.info("  Tool metrics: %s", self.enable_tool_metrics)
        logger.info("  File metrics: %s", self.enable_file_metrics)
        logger.info("  Balance metrics: %s", self.enable_balance_metrics)
        logger.info("  Feature metrics: %s", self.enable_feature_metrics)
        logger.info("  Usage window metrics: %s (windows: %s, refresh: %ds, external models: %s)",
                    self.enable_usage_window_metrics,
                    ",".join(label for label, _ in self.usage_windows) or "none",
                    self.usage_metrics_ttl,
                    self.external_model_regex.pattern if self.external_model_regex else "(not configured)")

        self.librechat_url = os.getenv("LIBRECHAT_URL", "")
        logger.info("LibreChat URL (health check): %s", self.librechat_url or "(not configured)")

        # Timezone for daily/weekly/monthly calendar boundaries. Defaults to UTC.
        # createdAt is stored as UTC; computing boundaries as tz-aware datetimes in
        # the configured zone lets PyMongo serialize them back to the correct UTC
        # instant, so the only effect is *where* the local day/week/month begins.
        tz_name = os.getenv("METRICS_TIMEZONE", "UTC")
        try:
            self.timezone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError) as e:
            logger.warning(
                "Invalid METRICS_TIMEZONE %r (%s); falling back to UTC", tz_name, e
            )
            self.timezone = timezone.utc
        logger.info("Metrics timezone (daily/weekly/monthly boundaries): %s", self.timezone)

        logger.info("Cache configuration:")
        logger.info("  Cache enabled: %s", self.cache_enabled)
        logger.info("  Cache TTL: %d seconds", self.cache_ttl)

    def _start_background_collection(self):
        """
        Start background thread for metrics collection.
        """
        if self.cache_enabled and self._collection_thread is None:
            self._stop_collection.clear()
            self._collection_thread = threading.Thread(
                target=self._collect_loop,
                daemon=True,
                name="MetricsCollectionThread"
            )
            self._collection_thread.start()
            logger.info("Background metrics collection thread started with TTL=%d seconds", self.cache_ttl)

    def _collect_loop(self):
        """
        Background loop that periodically collects all metrics.
        """
        while not self._stop_collection.is_set():
            try:
                logger.debug("Background collection: Starting metrics collection")
                start_time = time.time()

                # Collect all metrics into cache
                metrics = list(self._collect_all_metrics())

                # Update cache atomically
                with self._cache_lock:
                    self._metrics_cache = metrics
                    self._cache_timestamp = time.time()

                elapsed = time.time() - start_time
                logger.info("Background collection: Collected %d metrics in %.2f seconds",
                            len(metrics), elapsed)

            except Exception as e:
                logger.exception("Error in background collection loop: %s", e)

            # Sleep for cache_ttl seconds or until stop event
            self._stop_collection.wait(self.cache_ttl)

    def describe(self):
        """
        Return an empty descriptor list.

        prometheus_client's default Collector.describe() calls collect() to
        discover metric names, which means REGISTRY.register() would trigger a
        full (potentially very slow) DB collection at startup — blocking the
        process for the duration of every query.  Returning [] bypasses that
        duplicate-name check and lets the server start immediately.
        """
        return []

    def collect(self):
        """
        Collect metrics and yield Prometheus metrics.

        Behavior depends on cache state:
          - Cache enabled and populated: serve cached metrics.
          - Cache enabled but still warming up (background thread hasn't
            finished its first collection): yield nothing. The next scrape
            after warm-up will see real data. This avoids blocking the
            scrape and racing the background thread.
          - Cache disabled: collect fresh metrics on every scrape.
        """
        if self.cache_enabled:
            # Serve from cache
            with self._cache_lock:
                if self._metrics_cache is not None:
                    cache_age = time.time() - self._cache_timestamp if self._cache_timestamp else float('inf')
                    logger.debug("Serving metrics from cache (age: %.2f seconds)", cache_age)
                    yield from self._metrics_cache
                    return
                else:
                    # Cache is still warming up (background thread hasn't finished
                    # its first collection yet).  Return empty rather than falling
                    # through to a synchronous full collection, which would:
                    #   1. Block the scrape for the full query duration.
                    #   2. Run concurrently with the background thread, doubling
                    #      DB load on every scrape until the cache is warm.
                    logger.warning(
                        "Cache warm-up in progress; returning empty metrics until "
                        "background collection completes"
                    )
                    return

        # Cache disabled: collect fresh on every scrape.
        logger.debug("Collecting fresh metrics")
        yield from self._collect_all_metrics()

    def _collect_all_metrics(self):
        """
        Yield all enabled metrics. This is called by the background thread or directly.
        """
        # Clear caches at start of each collection
        self._rating_cache = None
        self._tool_cache = None

        # Health check - only emitted when LIBRECHAT_URL is configured
        yield from self.collect_status_code()

        # Basic metrics - message and conversation counts
        if self.enable_basic_metrics:
            yield from self.collect_message_count()
            yield from self.collect_error_message_count()
            yield from self.collect_conversation_count()

        # Token metrics - input/output token tracking
        if self.enable_token_metrics:
            yield from self.collect_input_token_count()
            yield from self.collect_output_token_count()

        # User metrics - user counts and activity
        if self.enable_user_metrics:
            yield from self.collect_active_user_count()
            yield from self.collect_active_conversation_count()
            yield from self.collect_registered_user_count()
            yield from self.collect_daily_unique_users()
            yield from self.collect_weekly_unique_users()
            yield from self.collect_monthly_unique_users()
            yield from self.collect_logged_in_users()

        # Model-specific metrics - per-model breakdowns
        if self.enable_model_metrics:
            yield from self.collect_message_count_per_model()
            yield from self.collect_error_count_per_model()
            if self.enable_token_metrics:  # Only if token metrics are also enabled
                yield from self.collect_input_token_count_per_model()
                yield from self.collect_output_token_count_per_model()

        # Time window metrics - 5-minute activity windows
        if self.enable_time_window_metrics:
            yield from self.collect_messages_5m()
            if self.enable_model_metrics:
                yield from self.collect_messages_per_model_5m()
                yield from self.collect_error_count_per_model_5m()
            if self.enable_token_metrics:
                yield from self.collect_token_counts_5m()
            if self.enable_basic_metrics:
                yield from self.collect_error_message_count_5m()

        # Rating metrics - user feedback and ratings
        if self.enable_rating_metrics:
            yield from self.collect_rating_counts()
            yield from self.collect_rating_counts_per_model()
            yield from self.collect_rating_counts_per_tag()
            yield from self.collect_rating_ratio()
            yield from self.collect_rated_message_count()
            yield from self.collect_model_tag_combinations()
            if self.enable_time_window_metrics:
                yield from self.collect_rating_counts_5m()

        # Tool usage metrics - tool calls and statistics
        if self.enable_tool_metrics:
            yield from self.collect_tool_calls_total()
            yield from self.collect_tool_calls_per_tool()
            yield from self.collect_tool_calls_per_model()
            yield from self.collect_tool_calls_per_endpoint()
            yield from self.collect_tool_call_errors_total()
            yield from self.collect_tool_call_errors_per_tool()
            yield from self.collect_tool_call_unknown_tools_total()
            yield from self.collect_tool_call_unknown_tools_per_model()
            yield from self.collect_tool_success_rate_per_tool()
            yield from self.collect_messages_with_tools()
            yield from self.collect_mcp_tool_calls_per_server()
            if self.enable_time_window_metrics:
                yield from self.collect_tool_calls_5m()
                yield from self.collect_tool_calls_per_tool_5m()
                yield from self.collect_tool_call_errors_5m()
                yield from self.collect_tool_call_unknown_tools_5m()
                yield from self.collect_tool_call_empty_outputs_per_tool_5m()
            if self.enable_user_metrics:
                yield from self.collect_active_tool_users()

        # File metrics - uploaded files
        if self.enable_file_metrics:
            yield from self.collect_uploaded_file_count()

        # Usage window metrics - users, answers and tokens per model over rolling windows
        if self.enable_usage_window_metrics and self.usage_windows:
            yield from self.collect_usage_window_metrics()

        # Balance metrics - users by remaining credits
        if self.enable_balance_metrics:
            yield from self.collect_balance_users()

        # Feature metrics - how much memories, agents, skills etc. are used
        if self.enable_feature_metrics:
            yield from self._collect_slow("feature", self._build_feature_metrics)

    def collect_status_code(self):
        """
        Return the HTTP status code of a HEAD request to the LibreChat web interface.

        Only emits a metric when LIBRECHAT_URL is configured. Returns -1 when the
        server is unreachable (connection error, timeout, DNS failure).
        """
        if not self.librechat_url:
            return
        try:
            req = urllib.request.Request(self.librechat_url, method="HEAD")
            with urllib.request.urlopen(req, timeout=5) as response:  # nosec B310
                value = float(response.status)
        except urllib.error.HTTPError as e:
            value = float(e.code)
        except Exception as e:
            logger.debug("LibreChat health check failed for %s: %s", self.librechat_url, e)
            value = -1.0
        yield GaugeMetricFamily(
            "librechat_status_code",
            "HTTP status code returned by the LibreChat web interface (-1 if unreachable)",
            value=value,
        )

    def collect_message_count(self):
        """
        Collect number of sent messages stored in the database.
        """
        try:
            total_messages = self.messages_collection.estimated_document_count()
            logger.debug("Messages count: %s", total_messages)
            yield GaugeMetricFamily(
                "librechat_messages_total",
                "Number of sent messages stored in the database",
                value=total_messages,
            )
        except Exception as e:
            logger.exception("Error collecting message count: %s", e)

    def collect_error_message_count(self):
        """
        Collect number of error messages in the database.
        """
        try:
            total_errors = self.messages_collection.count_documents(ERROR_MESSAGE)
            logger.debug("Error message count: %s", total_errors)
            yield CounterMetricFamily(
                "librechat_error_messages_total",
                "Number of error messages stored in the database",
                value=total_errors,
            )
        except Exception as e:
            logger.exception("Error collecting error message count: %s", e)

    def collect_input_token_count(self):
        """
        Collect total number of input tokens processed.
        """
        try:
            pipeline = [
                {
                    "$match": {
                        "sender": "User",
                        "tokenCount": {"$exists": True, "$ne": None},
                    }
                },
                {"$group": {"_id": None, "totalInputTokens": {"$sum": "$tokenCount"}}},
            ]
            results = list(self.messages_collection.aggregate(pipeline))
            total_input_tokens = results[0]["totalInputTokens"] if results else 0
            logger.debug("Total input tokens: %s", total_input_tokens)
            yield GaugeMetricFamily(
                "librechat_input_tokens_total",
                "Number of input tokens processed",
                value=total_input_tokens,
            )
        except Exception as e:
            logger.exception("Error collecting total input tokens: %s", e)

    def collect_output_token_count(self):
        """
        Collect total number of output tokens generated.
        """
        try:
            pipeline = [
                {
                    "$match": {
                        "sender": {"$ne": "User"},
                        "tokenCount": {"$exists": True, "$ne": None},
                    }
                },
                {"$group": {"_id": None, "totalOutputTokens": {"$sum": "$tokenCount"}}},
            ]
            results = list(self.messages_collection.aggregate(pipeline))
            total_output_tokens = results[0]["totalOutputTokens"] if results else 0
            logger.debug("Total output tokens: %s", total_output_tokens)
            yield GaugeMetricFamily(
                "librechat_output_tokens_total",
                "Total number of output tokens generated",
                value=total_output_tokens,
            )
        except Exception as e:
            logger.exception("Error collecting total output tokens: %s", e)

    def collect_conversation_count(self):
        """
        Collect number of started conversations stored in the database.
        """
        try:
            total_conversations = self.db["conversations"].estimated_document_count()
            logger.debug("Total conversations: %s", total_conversations)
            yield GaugeMetricFamily(
                "librechat_conversations_total",
                "Number of started conversations stored in the database",
                value=total_conversations,
            )
        except Exception as e:
            logger.exception("Error collecting conversation count: %s", e)

    def collect_message_count_per_model(self):
        """
        Collect number of messages per model.
        """
        try:
            pipeline = [
                {"$match": {"sender": {"$ne": "User"}}},
                {"$group": {"_id": "$model", "messageCount": {"$sum": 1}}},
            ]
            results = self.messages_collection.aggregate(pipeline)
            metric = GaugeMetricFamily(
                "librechat_messages_per_model_total",
                "Number of messages per model",
                labels=["model"],
            )
            for result in results:
                model = result["_id"] or "unknown"
                count = result["messageCount"]
                metric.add_metric([model], count)
                logger.debug("Number of message count for model %s: %s", model, count)
            yield metric
        except Exception as e:
            logger.exception("Error collecting messages count per model: %s", e)

    def collect_error_count_per_model(self):
        """
        Collect number of error messages per model.
        """
        try:
            pipeline = [
                {"$match": ERROR_MESSAGE},
                {"$group": {"_id": "$model", "errorCount": {"$sum": 1}}},
            ]
            results = self.messages_collection.aggregate(pipeline)
            metric = CounterMetricFamily(
                "librechat_errors_per_model_total",
                "Number of error messages per model",
                labels=["model"],
            )
            for result in results:
                model = result["_id"] or "unknown"
                error_count = result["errorCount"]
                metric.add_metric([model], error_count)
                logger.debug(
                    "Number of error messages for model %s: %s", model, error_count
                )
            yield metric
        except Exception as e:
            logger.exception("Error collecting error messages per model: %s", e)

    def collect_input_token_count_per_model(self):
        """
        Collect number of input tokens per model.
        User messages typically don't have the model field, so we resolve
        the model via conversationId from assistant messages.
        """
        try:
            # Get conversation → model mapping from assistant messages
            pipeline_conv_model = [
                {
                    "$match": {
                        "sender": {"$ne": "User"},
                        "model": {"$exists": True, "$ne": None},
                    }
                },
                {"$sort": {"createdAt": -1}},
                {
                    "$group": {
                        "_id": "$conversationId",
                        "model": {"$first": "$model"},
                    }
                },
            ]

            # Get user tokens per conversation
            pipeline_user_tokens = [
                {
                    "$match": {
                        "sender": "User",
                        "tokenCount": {"$exists": True, "$ne": None},
                    }
                },
                {
                    "$group": {
                        "_id": "$conversationId",
                        "totalTokens": {"$sum": "$tokenCount"},
                    }
                },
            ]

            results_conv_model = list(self.messages_collection.aggregate(pipeline_conv_model))
            results_user_tokens = list(self.messages_collection.aggregate(pipeline_user_tokens))

            # Build conversation → model map
            conv_model_map = {}
            for result in results_conv_model:
                conv_id = result["_id"]
                if conv_id is not None:
                    conv_model_map[conv_id] = result["model"] or "unknown"

            # Aggregate input tokens per model
            model_input_tokens = {}
            for result in results_user_tokens:
                conv_id = result["_id"]
                model = conv_model_map.get(conv_id, "unknown")
                model_input_tokens[model] = model_input_tokens.get(model, 0) + result["totalTokens"]

            metric = GaugeMetricFamily(
                "librechat_input_tokens_per_model_total",
                "Number of input tokens per model",
                labels=["model"],
            )
            for model, tokens in model_input_tokens.items():
                metric.add_metric([model], tokens)
                logger.debug("Input tokens for model %s: %s", model, tokens)
            yield metric
        except Exception as e:
            logger.exception("Error collecting number of input tokens per model", e)

    def collect_output_token_count_per_model(self):
        """
        Collect number of output tokens per model.
        """
        try:
            pipeline = [
                {
                    "$match": {
                        "sender": {"$ne": "User"},
                        "tokenCount": {"$exists": True, "$ne": None},
                        "model": {"$exists": True, "$ne": None},
                    }
                },
                {
                    "$group": {
                        "_id": "$model",
                        "totalOutputTokens": {"$sum": "$tokenCount"},
                    }
                },
            ]
            results = self.messages_collection.aggregate(pipeline)
            metric = GaugeMetricFamily(
                "librechat_output_tokens_per_model_total",
                "Number of output tokens per model",
                labels=["model"],
            )
            for result in results:
                model = result["_id"] or "unknown"
                tokens = result["totalOutputTokens"]
                metric.add_metric([model], tokens)
                logger.debug("Output tokens for model %s: %s", model, tokens)
            yield metric
        except Exception as e:
            logger.exception("Error collecting number of output tokens per model", e)

    def collect_active_user_count(self):
        """
        Collect number of users active within last 5 minutes.
        """
        try:
            five_minutes_ago = datetime.now(timezone.utc) - timedelta(minutes=5)
            active_users = len(
                self.messages_collection.distinct(
                    "user", {"createdAt": {"$gte": five_minutes_ago}}
                )
            )
            logger.debug("Number of active users: %s", active_users)
            yield GaugeMetricFamily(
                "librechat_active_users",
                "Number of active users",
                value=active_users,
            )
        except Exception as e:
            logger.exception("Error collecting number of active users: %s", e)

    def collect_active_conversation_count(self):
        """
        Collect number of conversations active within last 5 minutes.
        """
        try:
            five_minutes_ago = datetime.now(timezone.utc) - timedelta(minutes=5)
            active_conversations = len(
                self.messages_collection.distinct(
                    "conversationId", {"createdAt": {"$gte": five_minutes_ago}}
                )
            )
            logger.debug("Number of active conversations: %s", active_conversations)
            yield GaugeMetricFamily(
                "librechat_active_conversations",
                "Number of active conversations",
                value=active_conversations,
            )
        except Exception as e:
            logger.exception("Error collecting number of active conversations: %s", e)

    def collect_uploaded_file_count(self):
        """
        Collect number of uploaded files.
        """
        try:
            file_count = self.db["files"].estimated_document_count()
            yield GaugeMetricFamily(
                "librechat_uploaded_files_total",
                "Number of uploaded files",
                value=file_count,
            )
        except Exception as e:
            logger.exception("Error collecting uploaded files: %s", e)

    def collect_registered_user_count(self):
        """
        Collect number of registered users.
        """
        try:
            user_count = self.db["users"].estimated_document_count()
            logger.debug("Number of registered users: %s", user_count)
            yield GaugeMetricFamily(
                "librechat_registered_users_total",
                "Number of registered users",
                value=user_count,
            )
        except Exception as e:
            logger.exception("Error collecting number of registered users: %s", e)

    def _start_of_day(self):
        """Return the start of the current day (00:00) in the configured timezone."""
        return datetime.now(self.timezone).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

    def collect_daily_unique_users(self):
        """
        Collect number of unique users active in the current day.
        """
        try:
            start_of_day = self._start_of_day()
            unique_users = len(
                self.messages_collection.distinct(
                    "user", {"createdAt": {"$gte": start_of_day}}
                )
            )
            logger.debug("Daily unique users: %s", unique_users)
            yield GaugeMetricFamily(
                "librechat_daily_unique_users",
                "Number of unique users active in the current day",
                value=unique_users,
            )
        except Exception as e:
            logger.exception("Error collecting daily unique users: %s", e)

    def collect_weekly_unique_users(self):
        """
        Collect number of unique users active in the current week (starting from Monday).
        """
        try:
            # Calculate days since Monday (0=Monday, 1=Tuesday, etc.) in local time
            start_of_day = self._start_of_day()
            start_of_week = start_of_day - timedelta(days=start_of_day.weekday())

            unique_users = len(
                self.messages_collection.distinct(
                    "user", {"createdAt": {"$gte": start_of_week}}
                )
            )
            logger.debug("Weekly unique users: %s", unique_users)
            yield GaugeMetricFamily(
                "librechat_weekly_unique_users",
                "Number of unique users active in the current week (starting from Monday)",
                value=unique_users,
            )
        except Exception as e:
            logger.exception("Error collecting weekly unique users: %s", e)

    def collect_monthly_unique_users(self):
        """
        Collect number of unique users active in the current month.
        """
        try:
            # Get the start of current month (1st day 00:00:00) in local time
            start_of_month = self._start_of_day().replace(day=1)

            unique_users = len(
                self.messages_collection.distinct(
                    "user", {"createdAt": {"$gte": start_of_month}}
                )
            )
            logger.debug("Monthly unique users: %s", unique_users)
            yield GaugeMetricFamily(
                "librechat_monthly_unique_users",
                "Number of unique users active in the current month",
                value=unique_users,
            )
        except Exception as e:
            logger.exception("Error collecting monthly unique users: %s", e)

    def collect_logged_in_users(self):
        """
        Collect number of users with a login session that has not expired.
        """
        try:
            if "sessions" not in self.db.list_collection_names():
                return
            result = list(self.db["sessions"].aggregate([
                {"$match": {"expiration": {"$gt": datetime.now(timezone.utc)}}},
                {"$group": {"_id": "$user"}},
                {"$count": "count"},
            ]))
            logged_in = result[0]["count"] if result else 0
            logger.debug("Logged-in users: %s", logged_in)
            yield GaugeMetricFamily(
                "librechat_logged_in_users",
                "Number of users with a login session that has not expired",
                value=logged_in,
            )
        except Exception as e:
            logger.exception("Error collecting logged-in users: %s", e)

    def collect_messages_5m(self):
        """
        Collect message counts for the last 5 minutes.
        """
        try:
            now = datetime.now(timezone.utc)
            five_minutes_ago = now - timedelta(minutes=5)

            # 5-minute message count
            five_min_count = self.messages_collection.count_documents(
                {"createdAt": {"$gte": five_minutes_ago}}
            )
            yield GaugeMetricFamily(
                "librechat_messages_5m",
                "Number of messages sent in the last 5 minutes",
                value=five_min_count,
            )
            logger.debug("Messages in last 5 minutes: %s", five_min_count)

        except Exception as e:
            logger.exception("Error collecting messages per time period: %s", e)

    def collect_messages_per_model_5m(self):
        """
        Collect message counts per model for the last 5 minutes.
        """
        try:
            now = datetime.now(timezone.utc)
            five_minutes_ago = now - timedelta(minutes=5)

            # 5-minute messages per model
            pipeline_5m = [
                {
                    "$match": {
                        "sender": {"$ne": "User"},
                        "createdAt": {"$gte": five_minutes_ago},
                    }
                },
                {"$group": {"_id": "$model", "count": {"$sum": 1}}},
            ]
            results_5m = self.messages_collection.aggregate(pipeline_5m)
            metric_5m = GaugeMetricFamily(
                "librechat_messages_per_model_5m",
                "Number of messages per model in the last 5 minutes",
                labels=["model"],
            )
            for result in results_5m:
                model = result["_id"] or "unknown"
                count = result["count"]
                metric_5m.add_metric([model], count)
                logger.debug("Messages in last 5 minutes for model %s: %s", model, count)
            yield metric_5m

        except Exception as e:
            logger.exception("Error collecting messages per model per time period: %s", e)

    def collect_token_counts_5m(self):
        """
        Collect token counts for the last 5 minutes.
        """
        try:
            now = datetime.now(timezone.utc)
            five_minutes_ago = now - timedelta(minutes=5)

            # 5-minute input tokens
            pipeline_input_5m = [
                {
                    "$match": {
                        "sender": "User",
                        "tokenCount": {"$exists": True, "$ne": None},
                        "createdAt": {"$gte": five_minutes_ago},
                    }
                },
                {"$group": {"_id": None, "totalTokens": {"$sum": "$tokenCount"}}},
            ]
            results_input_5m = list(self.messages_collection.aggregate(pipeline_input_5m))
            input_tokens_5m = results_input_5m[0]["totalTokens"] if results_input_5m else 0
            yield GaugeMetricFamily(
                "librechat_input_tokens_5m",
                "Number of input tokens used in the last 5 minutes",
                value=input_tokens_5m,
            )
            logger.debug("Input tokens in last 5 minutes: %s", input_tokens_5m)

            # 5-minute output tokens
            pipeline_output_5m = [
                {
                    "$match": {
                        "sender": {"$ne": "User"},
                        "tokenCount": {"$exists": True, "$ne": None},
                        "createdAt": {"$gte": five_minutes_ago},
                    }
                },
                {"$group": {"_id": None, "totalTokens": {"$sum": "$tokenCount"}}},
            ]
            results_output_5m = list(self.messages_collection.aggregate(pipeline_output_5m))
            output_tokens_5m = results_output_5m[0]["totalTokens"] if results_output_5m else 0
            yield GaugeMetricFamily(
                "librechat_output_tokens_5m",
                "Number of output tokens generated in the last 5 minutes",
                value=output_tokens_5m,
            )
            logger.debug("Output tokens in last 5 minutes: %s", output_tokens_5m)

            # Per-model output token counts (5m) - assistant messages have the model field
            pipeline_output_model_5m = [
                {
                    "$match": {
                        "sender": {"$ne": "User"},
                        "tokenCount": {"$exists": True, "$ne": None},
                        "model": {"$exists": True, "$ne": None},
                        "createdAt": {"$gte": five_minutes_ago},
                    }
                },
                {
                    "$group": {
                        "_id": "$model",
                        "totalTokens": {"$sum": "$tokenCount"},
                    }
                },
            ]

            # Per-model input token counts (5m) - User messages typically don't have
            # the model field, so we resolve the model via conversationId from
            # assistant messages in the same time window.

            # Step 1: Get conversation → model mapping from assistant messages
            pipeline_conv_model_5m = [
                {
                    "$match": {
                        "sender": {"$ne": "User"},
                        "model": {"$exists": True, "$ne": None},
                        "createdAt": {"$gte": five_minutes_ago},
                    }
                },
                {"$sort": {"createdAt": -1}},
                {
                    "$group": {
                        "_id": "$conversationId",
                        "model": {"$first": "$model"},
                    }
                },
            ]

            # Step 2: Get user tokens per conversation
            pipeline_user_tokens_5m = [
                {
                    "$match": {
                        "sender": "User",
                        "tokenCount": {"$exists": True, "$ne": None},
                        "createdAt": {"$gte": five_minutes_ago},
                    }
                },
                {
                    "$group": {
                        "_id": "$conversationId",
                        "totalTokens": {"$sum": "$tokenCount"},
                    }
                },
            ]

            results_output_model_5m = list(self.messages_collection.aggregate(pipeline_output_model_5m))
            results_conv_model_5m = list(self.messages_collection.aggregate(pipeline_conv_model_5m))
            results_user_tokens_5m = list(self.messages_collection.aggregate(pipeline_user_tokens_5m))

            input_metric_5m = GaugeMetricFamily(
                "librechat_model_input_tokens_5m",
                "Input tokens per model in the last 5 minutes",
                labels=["model"],
            )

            output_metric_5m = GaugeMetricFamily(
                "librechat_model_output_tokens_5m",
                "Output tokens per model in the last 5 minutes",
                labels=["model"],
            )

            # Build conversation → model map
            conv_model_map = {}
            for result in results_conv_model_5m:
                conv_id = result["_id"]
                if conv_id is not None:
                    conv_model_map[conv_id] = result["model"] or "unknown"

            # Aggregate input tokens per model using conversation → model mapping
            model_input_tokens = {}
            for result in results_user_tokens_5m:
                conv_id = result["_id"]
                model = conv_model_map.get(conv_id, "unknown")
                model_input_tokens[model] = model_input_tokens.get(model, 0) + result["totalTokens"]

            # Aggregate output tokens per model
            model_output_tokens = {}
            for result in results_output_model_5m:
                model = result["_id"] or "unknown"
                model_output_tokens[model] = model_output_tokens.get(model, 0) + result["totalTokens"]

            # Combine all models from both input and output
            all_models = set(model_input_tokens.keys()) | set(model_output_tokens.keys())
            for model in all_models:
                input_count = model_input_tokens.get(model, 0)
                output_count = model_output_tokens.get(model, 0)
                input_metric_5m.add_metric([model], input_count)
                output_metric_5m.add_metric([model], output_count)
                logger.debug(
                    "Model %s tokens in last 5 minutes: input=%s, output=%s",
                    model, input_count, output_count
                )

            yield input_metric_5m
            yield output_metric_5m

        except Exception as e:
            logger.exception("Error collecting token counts per time period: %s", e)

    def collect_error_message_count_5m(self):
        """
        Collect number of error messages in the last 5 minutes.
        """
        try:
            now = datetime.now(timezone.utc)
            five_minutes_ago = now - timedelta(minutes=5)

            error_count_5m = self.messages_collection.count_documents(
                {**ERROR_MESSAGE, "createdAt": {"$gte": five_minutes_ago}}
            )
            yield GaugeMetricFamily(
                "librechat_error_messages_5m",
                "Number of error messages in the last 5 minutes",
                value=error_count_5m,
            )
            logger.debug("Error messages in last 5 minutes: %s", error_count_5m)
        except Exception as e:
            logger.exception("Error collecting error message count in last 5 minutes: %s", e)

    def collect_error_count_per_model_5m(self):
        """
        Collect number of error messages per model in the last 5 minutes.
        """
        try:
            now = datetime.now(timezone.utc)
            five_minutes_ago = now - timedelta(minutes=5)

            pipeline_5m = [
                {
                    "$match": {
                        **ERROR_MESSAGE,
                        "createdAt": {"$gte": five_minutes_ago},
                        "model": {"$exists": True, "$ne": None},
                    }
                },
                {"$group": {"_id": "$model", "errorCount": {"$sum": 1}}},
            ]
            results_5m = self.messages_collection.aggregate(pipeline_5m)
            metric_5m = GaugeMetricFamily(
                "librechat_errors_per_model_5m",
                "Number of error messages per model in the last 5 minutes",
                labels=["model"],
            )
            for result in results_5m:
                model = result["_id"] or "unknown"
                error_count = result["errorCount"]
                metric_5m.add_metric([model], error_count)
                logger.debug(
                    "Error messages in last 5 minutes for model %s: %s", model, error_count
                )
            yield metric_5m
        except Exception as e:
            logger.exception("Error collecting error messages per model in last 5 minutes: %s", e)

    def _fetch_all_rating_metrics(self):
        """
        Fetch all rating metrics using separate MongoDB aggregation queries.
        This approach is compatible with AWS DocumentDB and other MongoDB-compatible databases.
        Uses sequential queries to gather all rating data efficiently.
        """
        try:
            five_minutes_ago = datetime.now(timezone.utc) - timedelta(minutes=5)

            # Initialize cache
            cache = {
                'total_thumbs_up': 0,
                'total_thumbs_down': 0,
                'per_model': {},
                'per_tag': {},
                'model_tag_combos': {},
                'thumbs_up_5m': 0,
                'thumbs_down_5m': 0,
                'rated_count': 0
            }

            # Query 1: Total ratings by type
            total_ratings_pipeline = [
                {"$match": {"feedback.rating": {"$in": ["thumbsUp", "thumbsDown"]}}},
                {"$group": {"_id": "$feedback.rating", "count": {"$sum": 1}}}
            ]
            for item in self.messages_collection.aggregate(total_ratings_pipeline):
                if item['_id'] == 'thumbsUp':
                    cache['total_thumbs_up'] = item['count']
                elif item['_id'] == 'thumbsDown':
                    cache['total_thumbs_down'] = item['count']

            # Query 2: Per-model ratings
            per_model_pipeline = [
                {
                    "$match": {
                        "feedback.rating": {"$in": ["thumbsUp", "thumbsDown"]},
                        "model": {"$exists": True, "$ne": None}
                    }
                },
                {
                    "$group": {
                        "_id": {"model": "$model", "rating": "$feedback.rating"},
                        "count": {"$sum": 1}
                    }
                }
            ]
            for item in self.messages_collection.aggregate(per_model_pipeline):
                model = item['_id']['model'] or 'unknown'
                rating = item['_id']['rating']
                if model not in cache['per_model']:
                    cache['per_model'][model] = {'thumbsUp': 0, 'thumbsDown': 0, 'total': 0}
                cache['per_model'][model][rating] = item['count']
                cache['per_model'][model]['total'] += item['count']

            # Query 3: Per-tag ratings, split by rating direction.
            # Each LibreChat feedback tag belongs to exactly one rating
            # (thumbsUp/thumbsDown), so grouping by both keeps positive and
            # negative tags from being collapsed into a single count.
            per_tag_pipeline = [
                {"$match": {"feedback.tag": {"$exists": True, "$ne": None}}},
                {
                    "$group": {
                        "_id": {"tag": "$feedback.tag", "rating": "$feedback.rating"},
                        "count": {"$sum": 1}
                    }
                }
            ]
            for item in self.messages_collection.aggregate(per_tag_pipeline):
                tag = item['_id']['tag'] or 'unknown'
                rating = item['_id'].get('rating') or 'unknown'
                cache['per_tag'][(tag, rating)] = item['count']

            # Query 4: Model-tag combinations
            model_tag_pipeline = [
                {
                    "$match": {
                        "feedback.tag": {"$exists": True, "$ne": None},
                        "feedback.rating": {"$exists": True, "$ne": None},
                        "model": {"$exists": True, "$ne": None}
                    }
                },
                {
                    "$group": {
                        "_id": {
                            "model": "$model",
                            "tag": "$feedback.tag",
                            "rating": "$feedback.rating"
                        },
                        "count": {"$sum": 1}
                    }
                }
            ]
            for item in self.messages_collection.aggregate(model_tag_pipeline):
                model = item['_id']['model'] or 'unknown'
                tag = item['_id']['tag'] or 'unknown'
                rating = item['_id']['rating']
                key = (model, tag, rating)
                cache['model_tag_combos'][key] = item['count']

            # Query 5: 5-minute ratings
            ratings_5m_pipeline = [
                {
                    "$match": {
                        "feedback.rating": {"$in": ["thumbsUp", "thumbsDown"]},
                        "updatedAt": {"$gte": five_minutes_ago}
                    }
                },
                {"$group": {"_id": "$feedback.rating", "count": {"$sum": 1}}}
            ]
            for item in self.messages_collection.aggregate(ratings_5m_pipeline):
                if item['_id'] == 'thumbsUp':
                    cache['thumbs_up_5m'] = item['count']
                elif item['_id'] == 'thumbsDown':
                    cache['thumbs_down_5m'] = item['count']

            # Query 6: Total rated messages count
            rated_count_pipeline = [
                {"$match": {"feedback": {"$exists": True, "$ne": None}}},
                {"$group": {"_id": None, "count": {"$sum": 1}}}
            ]
            rated_results = list(self.messages_collection.aggregate(rated_count_pipeline))
            if rated_results:
                cache['rated_count'] = rated_results[0]['count']

            self._rating_cache = cache
            logger.debug("Rating metrics cached: %d models, %d tags, %d combos",
                         len(cache['per_model']), len(cache['per_tag']), len(cache['model_tag_combos']))

        except Exception as e:
            logger.exception("Error fetching rating metrics: %s", e)
            # Initialize empty cache on error
            self._rating_cache = {
                'total_thumbs_up': 0,
                'total_thumbs_down': 0,
                'per_model': {},
                'per_tag': {},
                'model_tag_combos': {},
                'thumbs_up_5m': 0,
                'thumbs_down_5m': 0,
                'rated_count': 0
            }

    def collect_rating_counts(self):
        """
        Collect total number of thumbs up and thumbs down ratings.
        OPTIMIZED: Uses cached data from _fetch_all_rating_metrics
        """
        try:
            if not hasattr(self, '_rating_cache') or self._rating_cache is None:
                self._fetch_all_rating_metrics()

            data = self._rating_cache
            thumbs_up_count = data['total_thumbs_up']
            thumbs_down_count = data['total_thumbs_down']

            logger.debug("Total thumbs up: %s", thumbs_up_count)
            logger.debug("Total thumbs down: %s", thumbs_down_count)

            yield GaugeMetricFamily(
                "librechat_thumbs_up_total",
                "Total number of thumbs up ratings",
                value=thumbs_up_count,
            )
            yield GaugeMetricFamily(
                "librechat_thumbs_down_total",
                "Total number of thumbs down ratings",
                value=thumbs_down_count,
            )
        except Exception as e:
            logger.exception("Error collecting rating counts: %s", e)

    def collect_rating_counts_per_model(self):
        """
        Collect rating counts per model.
        OPTIMIZED: Uses cached data from _fetch_all_rating_metrics
        """
        try:
            if self._rating_cache is None:
                self._fetch_all_rating_metrics()

            data = self._rating_cache['per_model']

            metric_up = GaugeMetricFamily(
                "librechat_thumbs_up_per_model",
                "Number of thumbs up ratings per model",
                labels=["model"],
            )
            metric_down = GaugeMetricFamily(
                "librechat_thumbs_down_per_model",
                "Number of thumbs down ratings per model",
                labels=["model"],
            )
            metric_ratio = GaugeMetricFamily(
                "librechat_rating_ratio_per_model",
                "Percentage of positive ratings per model (0-100)",
                labels=["model"],
            )

            for model, counts in data.items():
                thumbs_up = counts.get('thumbsUp', 0)
                thumbs_down = counts.get('thumbsDown', 0)
                total = counts.get('total', 0)

                metric_up.add_metric([model], thumbs_up)
                metric_down.add_metric([model], thumbs_down)

                ratio = (thumbs_up / total * 100) if total > 0 else 0
                metric_ratio.add_metric([model], ratio)

                logger.debug("Thumbs up for model %s: %s", model, thumbs_up)
                logger.debug("Thumbs down for model %s: %s", model, thumbs_down)
                logger.debug("Rating ratio for model %s: %.2f%% (%d/%d)", model, ratio, thumbs_up, total)

            yield metric_up
            yield metric_down
            yield metric_ratio

        except Exception as e:
            logger.exception("Error collecting rating counts per model: %s", e)

    def collect_rating_counts_per_tag(self):
        """
        Collect rating counts per feedback tag.
        OPTIMIZED: Uses cached data from _fetch_all_rating_metrics
        """
        try:
            if self._rating_cache is None:
                self._fetch_all_rating_metrics()

            data = self._rating_cache['per_tag']

            metric = GaugeMetricFamily(
                "librechat_rating_counts_per_tag",
                "Number of ratings per feedback tag and rating direction",
                labels=["tag", "rating"],
            )

            for (tag, rating), count in data.items():
                metric.add_metric([tag, rating], count)
                logger.debug("Rating count for tag %s (%s): %s", tag, rating, count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting rating counts per tag: %s", e)

    def collect_rating_ratio(self):
        """
        Collect overall rating ratio (percentage of positive ratings).
        OPTIMIZED: Uses cached data from _fetch_all_rating_metrics
        """
        try:
            if self._rating_cache is None:
                self._fetch_all_rating_metrics()

            thumbs_up = self._rating_cache['total_thumbs_up']
            thumbs_down = self._rating_cache['total_thumbs_down']
            total = thumbs_up + thumbs_down

            ratio = (thumbs_up / total * 100) if total > 0 else 0
            logger.debug("Overall rating ratio: %.2f%% (%d/%d)", ratio, thumbs_up, total)

            yield GaugeMetricFamily(
                "librechat_overall_rating_ratio",
                "Overall percentage of positive ratings (0-100)",
                value=ratio,
            )
        except Exception as e:
            logger.exception("Error collecting overall rating ratio: %s", e)

    def collect_rating_counts_5m(self):
        """
        Collect rating counts in the last 5 minutes.
        OPTIMIZED: Uses cached data from _fetch_all_rating_metrics
        """
        try:
            if self._rating_cache is None:
                self._fetch_all_rating_metrics()

            thumbs_up_5m = self._rating_cache['thumbs_up_5m']
            thumbs_down_5m = self._rating_cache['thumbs_down_5m']

            logger.debug("Thumbs up in last 5 minutes: %s", thumbs_up_5m)
            logger.debug("Thumbs down in last 5 minutes: %s", thumbs_down_5m)

            yield GaugeMetricFamily(
                "librechat_thumbs_up_5m",
                "Number of thumbs up ratings in the last 5 minutes",
                value=thumbs_up_5m,
            )
            yield GaugeMetricFamily(
                "librechat_thumbs_down_5m",
                "Number of thumbs down ratings in the last 5 minutes",
                value=thumbs_down_5m,
            )
        except Exception as e:
            logger.exception("Error collecting rating counts in last 5 minutes: %s", e)

    def collect_rated_message_count(self):
        """
        Collect total number of messages that have ratings.
        OPTIMIZED: Uses cached data from _fetch_all_rating_metrics
        """
        try:
            if self._rating_cache is None:
                self._fetch_all_rating_metrics()

            rated_count = self._rating_cache['rated_count']
            logger.debug("Total rated messages: %s", rated_count)

            yield GaugeMetricFamily(
                "librechat_rated_messages_total",
                "Total number of messages that have ratings",
                value=rated_count,
            )
        except Exception as e:
            logger.exception("Error collecting rated message count: %s", e)

    def collect_model_tag_combinations(self):
        """
        Collect rating counts for model and tag combinations.
        OPTIMIZED: Uses cached data from _fetch_all_rating_metrics
        """
        try:
            if self._rating_cache is None:
                self._fetch_all_rating_metrics()

            data = self._rating_cache['model_tag_combos']

            # Separate metrics for thumbs up and thumbs down
            metric_up = GaugeMetricFamily(
                "librechat_model_tag_thumbs_up",
                "Number of thumbs up ratings per model and tag combination",
                labels=["model", "tag"],
            )
            metric_down = GaugeMetricFamily(
                "librechat_model_tag_thumbs_down",
                "Number of thumbs down ratings per model and tag combination",
                labels=["model", "tag"],
            )

            for (model, tag, rating), count in data.items():
                if rating == "thumbsUp":
                    metric_up.add_metric([model, tag], count)
                    logger.debug("Thumbs up for model %s, tag %s: %s", model, tag, count)
                elif rating == "thumbsDown":
                    metric_down.add_metric([model, tag], count)
                    logger.debug("Thumbs down for model %s, tag %s: %s", model, tag, count)

            yield metric_up
            yield metric_down
        except Exception as e:
            logger.exception("Error collecting model tag combinations: %s", e)

    def _fetch_all_tool_metrics(self):
        """
        Fetch all tool metrics using consolidated MongoDB aggregation queries.

        DocumentDB / large-collection strategy
        ----------------------------------------
        The naive approach is to $unwind the entire `content` array and then
        $match on content.type == "tool_call".  This is catastrophically slow
        because the content array can contain large blobs (images, long text)
        and DocumentDB must materialise every element before filtering.

        Instead we:
          1. Pre-filter at the document level with a $match that uses the
             multikey index on content.type (only messages that have ≥1
             tool_call item are fetched).
          2. Use $project + $filter to extract just the tool_call items into a
             tiny derived array "_tc" — one small object per call, not the
             full content blob.
          3. $unwind the tiny "_tc" array (typically 1-3 items vs 10-50+).
          4. $group on that cheap unwound field.

        This collapses what used to be 11 sequential queries each doing a full
        content-array expansion into 4 queries that work on a fraction of the
        data.
        """
        try:
            five_minutes_ago = datetime.now(timezone.utc) - timedelta(minutes=5)
            has_tool_call = {"content.type": "tool_call"}

            # Initialize cache
            cache = {
                'total_calls': 0,
                'per_tool': {},
                'per_model': {},
                'per_endpoint': {},
                'errors_per_tool': {},
                'total_errors': 0,
                'unknown_per_tool': {},
                'unknown_per_model': {},
                'total_unknown': 0,
                'calls_5m': 0,
                'per_tool_5m': {},
                'errors_5m': 0,
                'unknown_5m': 0,
                'empty_outputs_per_tool_5m': {},
                'messages_with_tools': 0,
                'active_tool_users': 0
            }

            # Shared $project stage: keep only the fields we need and shrink
            # the content array down to just {name, output} for tool_call items.
            # Processing this tiny array is orders of magnitude cheaper than
            # unwinding the full content array with all its blobs.
            extract_tc_project = {
                "$project": {
                    "model": 1,
                    "endpoint": 1,
                    "user": 1,
                    "_tc": {
                        "$filter": {
                            "input": {"$ifNull": ["$content", []]},
                            "as": "c",
                            "cond": {"$eq": ["$$c.type", "tool_call"]}
                        }
                    }
                }
            }

            # ── Query A (all-time): total calls + per-tool + per-model + per-endpoint
            # Single pipeline pass over the pre-filtered document set.
            all_time_pipeline = [
                {"$match": has_tool_call},
                extract_tc_project,
                {"$unwind": "$_tc"},   # unwind the tiny tool-calls-only array
                {
                    "$group": {
                        "_id": {
                            "tool":     {"$ifNull": ["$_tc.tool_call.name", "unknown"]},
                            "model":    {"$ifNull": ["$model",    None]},
                            "endpoint": {"$ifNull": ["$endpoint", None]},
                        },
                        "count": {"$sum": 1}
                    }
                }
            ]
            for item in self.messages_collection.aggregate(all_time_pipeline):
                gid = item["_id"]
                tool = gid.get("tool") or "unknown"
                model = gid.get("model") or "unknown"
                ep = gid.get("endpoint") or "unknown"
                cnt = item["count"]

                cache["total_calls"] += cnt
                cache["per_tool"][tool] = cache["per_tool"].get(tool, 0) + cnt
                if gid.get("model"):
                    cache["per_model"][(model, tool)] = (
                        cache["per_model"].get((model, tool), 0) + cnt
                    )
                if gid.get("endpoint"):
                    cache["per_endpoint"][(ep, tool)] = (
                        cache["per_endpoint"].get((ep, tool), 0) + cnt
                    )

            # ── Query B (all-time): error counts per tool
            # $regexMatch with options:"i" matches both capitalised and lowercase
            # variants emitted by LibreChat (ToolService.js vs assistants/chatV1.js).
            # The agents framework reports failures as "Error: ... tool call failed:"
            # or "Error: ...\n Please fix your mistakes." (as LibreChat itself
            # classifies them), and MCP servers as "Error calling tool ...".
            # An explicit $type guard ensures $regexMatch only ever sees a string;
            # non-string outputs (structured objects, numbers) are mapped to "".
            # We avoid $convert coercion because Azure Cosmos DB / DocumentDB do not
            # take its onError branch for unsupported types, leaking a non-string
            # value into $regexMatch (error 51104). See issue #67.
            error_regex = (
                r"error processing tool"
                r"|^error calling tool"
                r"|^error:\s*(\[[^\]]*\]\s*)*tool call failed:"
                r"|^error:[\s\S]*please fix your mistakes\.?\s*$"
            )
            # A call cancelled because the user sent a message while it ran
            # (LibreChat v0.8.9 steering) is reported as "Error: Interrupted by a
            # user message. ... Please fix your mistakes." The tool did not fail,
            # so it is not counted.
            interrupted_regex = r"^error:\s*interrupted by a user message"
            # A call to a tool the model was not given (an invented name such as
            # "bash", or a tool not enabled in that chat) is the model's mistake,
            # not a failing tool. LibreChat reports it as "Error: Tool bash not
            # found", its agents package as 'Tool "bash" not found.' or
            # "Tool 'bash' not found. Available tools: ...". These are counted
            # as unknown tools instead of errors.
            unknown_tool_regex = r"^error:\s*tool\s+[\"']?[^\s\"']+[\"']?\s+not found"

            def as_text(field):
                return {
                    "$cond": [
                        {"$eq": [{"$type": field}, "string"]},
                        field,
                        ""
                    ]
                }

            def unknown_tool_match(field):
                return {"$regexMatch": {"input": as_text(field), "regex": unknown_tool_regex, "options": "i"}}

            def error_match(field):
                text = as_text(field)
                return {
                    "$and": [
                        {"$regexMatch": {"input": text, "regex": error_regex, "options": "i"}},
                        {"$not": [{"$regexMatch": {"input": text, "regex": interrupted_regex, "options": "i"}}]},
                        {"$not": [unknown_tool_match(field)]}
                    ]
                }

            errors_pipeline = [
                {"$match": has_tool_call},
                {
                    "$project": {
                        "model": 1,
                        "_tc_err": {
                            "$filter": {
                                "input": {"$ifNull": ["$content", []]},
                                "as": "c",
                                "cond": {
                                    "$and": [
                                        {"$eq": ["$$c.type", "tool_call"]},
                                        {"$or": [
                                            error_match("$$c.tool_call.output"),
                                            unknown_tool_match("$$c.tool_call.output")
                                        ]}
                                    ]
                                }
                            }
                        }
                    }
                },
                {"$match": {"_tc_err": {"$ne": []}}},   # skip docs with no errors
                {"$unwind": "$_tc_err"},
                {
                    "$group": {
                        "_id": {
                            "tool": {"$ifNull": ["$_tc_err.tool_call.name", "unknown"]},
                            "model": {"$ifNull": ["$model", "unknown"]},
                        },
                        "error_count": {"$sum": {"$cond": [error_match("$_tc_err.tool_call.output"), 1, 0]}},
                        "unknown_count": {"$sum": {"$cond": [unknown_tool_match("$_tc_err.tool_call.output"), 1, 0]}}
                    }
                }
            ]
            for item in self.messages_collection.aggregate(errors_pipeline):
                tool = item["_id"].get("tool") or "unknown"
                model = item["_id"].get("model") or "unknown"
                err_cnt = item["error_count"]
                unknown_cnt = item["unknown_count"]
                if err_cnt:
                    cache["errors_per_tool"][tool] = cache["errors_per_tool"].get(tool, 0) + err_cnt
                    cache["total_errors"] += err_cnt
                if unknown_cnt:
                    cache["unknown_per_tool"][tool] = cache["unknown_per_tool"].get(tool, 0) + unknown_cnt
                    per_model = cache["unknown_per_model"]
                    per_model[(model, tool)] = per_model.get((model, tool), 0) + unknown_cnt
                    cache["total_unknown"] += unknown_cnt

            # ── Query C (5-minute): total calls + per-tool + errors + empty outputs
            # Time filter comes first so DocumentDB uses the updatedAt index
            # before touching the content array at all.
            # An empty output is the empty string, which LibreChat's web search
            # stores when the search returned no results. A call without an
            # output (a provider's own web search, an unfinished call) is not
            # empty: $eq does not match a missing field or null to "".
            has_tool_call_5m = {"updatedAt": {"$gte": five_minutes_ago}, **has_tool_call}
            five_min_pipeline = [
                {"$match": has_tool_call_5m},
                {
                    "$project": {
                        "user": 1,
                        "_tc": {
                            "$filter": {
                                "input": {"$ifNull": ["$content", []]},
                                "as": "c",
                                "cond": {"$eq": ["$$c.type", "tool_call"]}
                            }
                        }
                    }
                },
                {"$unwind": "$_tc"},
                {
                    "$group": {
                        "_id": {"$ifNull": ["$_tc.tool_call.name", "unknown"]},
                        "count": {"$sum": 1},
                        "error_count": {
                            "$sum": {
                                "$cond": [
                                    error_match("$_tc.tool_call.output"),
                                    1,
                                    0
                                ]
                            }
                        },
                        "unknown_count": {
                            "$sum": {"$cond": [unknown_tool_match("$_tc.tool_call.output"), 1, 0]}
                        },
                        "empty_count": {
                            "$sum": {"$cond": [{"$eq": ["$_tc.tool_call.output", ""]}, 1, 0]}
                        }
                    }
                }
            ]
            for item in self.messages_collection.aggregate(five_min_pipeline):
                tool = item["_id"] or "unknown"
                cache["calls_5m"] += item["count"]
                cache["per_tool_5m"][tool] = item["count"]
                cache["errors_5m"] += item.get("error_count", 0)
                cache["unknown_5m"] += item.get("unknown_count", 0)
                cache["empty_outputs_per_tool_5m"][tool] = item.get("empty_count", 0)

            # ── Query D: messages with tool calls + active tool users (5m)
            # count_documents uses the multikey index — no aggregation needed.
            cache["messages_with_tools"] = self.messages_collection.count_documents(has_tool_call)

            active_tool_users_result = list(self.messages_collection.aggregate([
                {"$match": has_tool_call_5m},
                {"$group": {"_id": "$user"}},
                {"$count": "count"}
            ]))
            if active_tool_users_result:
                cache["active_tool_users"] = active_tool_users_result[0]["count"]

            self._tool_cache = cache
            logger.debug("Tool metrics cached: %d tools, %d model combinations, %d endpoint combinations",
                         len(cache['per_tool']), len(cache['per_model']), len(cache['per_endpoint']))

        except Exception as e:
            logger.exception("Error fetching tool metrics: %s", e)
            # Initialize empty cache on error
            self._tool_cache = {
                'total_calls': 0,
                'per_tool': {},
                'per_model': {},
                'per_endpoint': {},
                'errors_per_tool': {},
                'total_errors': 0,
                'unknown_per_tool': {},
                'unknown_per_model': {},
                'total_unknown': 0,
                'calls_5m': 0,
                'per_tool_5m': {},
                'errors_5m': 0,
                'unknown_5m': 0,
                'empty_outputs_per_tool_5m': {},
                'messages_with_tools': 0,
                'active_tool_users': 0
            }

    def collect_tool_calls_total(self):
        """
        Collect total number of tool calls.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            total_calls = self._tool_cache['total_calls']
            logger.debug("Total tool calls: %s", total_calls)

            yield GaugeMetricFamily(
                "librechat_tool_calls_total",
                "Total number of tool calls made",
                value=total_calls,
            )
        except Exception as e:
            logger.exception("Error collecting total tool calls: %s", e)

    def collect_tool_calls_per_tool(self):
        """
        Collect number of tool calls per tool type.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            data = self._tool_cache['per_tool']

            metric = GaugeMetricFamily(
                "librechat_tool_calls_per_tool",
                "Number of calls per tool type",
                labels=["tool_name"],
            )

            for tool, count in data.items():
                metric.add_metric([tool], count)
                logger.debug("Tool calls for %s: %s", tool, count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting tool calls per tool: %s", e)

    def collect_tool_calls_per_model(self):
        """
        Collect number of tool calls per model and tool combination.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            data = self._tool_cache['per_model']

            metric = GaugeMetricFamily(
                "librechat_tool_calls_per_model",
                "Number of tool calls per model and tool combination",
                labels=["model", "tool_name"],
            )

            for (model, tool), count in data.items():
                metric.add_metric([model, tool], count)
                logger.debug("Tool calls for model %s, tool %s: %s", model, tool, count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting tool calls per model: %s", e)

    def collect_tool_calls_per_endpoint(self):
        """
        Collect number of tool calls per endpoint and tool combination.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            data = self._tool_cache['per_endpoint']

            metric = GaugeMetricFamily(
                "librechat_tool_calls_per_endpoint",
                "Number of tool calls per endpoint and tool combination",
                labels=["api_endpoint", "tool_name"],
            )

            for (endpoint, tool), count in data.items():
                metric.add_metric([endpoint, tool], count)
                logger.debug("Tool calls for endpoint %s, tool %s: %s", endpoint, tool, count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting tool calls per endpoint: %s", e)

    def collect_tool_call_errors_total(self):
        """
        Collect total number of failed tool calls.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            total_errors = self._tool_cache['total_errors']
            logger.debug("Total tool call errors: %s", total_errors)

            yield CounterMetricFamily(
                "librechat_tool_call_errors_total",
                "Total number of failed tool calls",
                value=total_errors,
            )
        except Exception as e:
            logger.exception("Error collecting total tool call errors: %s", e)

    def collect_tool_call_errors_per_tool(self):
        """
        Collect number of failed tool calls per tool.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            data = self._tool_cache['errors_per_tool']

            metric = CounterMetricFamily(
                "librechat_tool_call_errors_per_tool",
                "Number of failed tool calls per tool",
                labels=["tool_name"],
            )

            for tool, error_count in data.items():
                metric.add_metric([tool], error_count)
                logger.debug("Tool call errors for %s: %s", tool, error_count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting tool call errors per tool: %s", e)

    def collect_tool_call_unknown_tools_total(self):
        """
        Collect the number of calls to a tool the model was not given, such as
        an invented name. These are not counted as tool call errors.
        Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            total_unknown = self._tool_cache['total_unknown']
            logger.debug("Total calls to unknown tools: %s", total_unknown)

            yield CounterMetricFamily(
                "librechat_tool_call_unknown_tools_total",
                "Number of calls to a tool the model was not given",
                value=total_unknown,
            )
        except Exception as e:
            logger.exception("Error collecting total calls to unknown tools: %s", e)

    def collect_tool_call_unknown_tools_per_model(self):
        """
        Collect the number of calls to a tool the model was not given, per model
        (the agent id for agents) and the tool name the model asked for.
        Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            data = self._tool_cache['unknown_per_model']

            metric = CounterMetricFamily(
                "librechat_tool_call_unknown_tools_per_model",
                "Number of calls to a tool the model was not given, per model and tool name",
                labels=["model", "tool_name"],
            )

            for (model, tool), count in data.items():
                metric.add_metric([model, tool], count)
                logger.debug("Calls to unknown tool %s by %s: %s", tool, model, count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting calls to unknown tools per model: %s", e)

    def collect_mcp_tool_calls_per_server(self):
        """
        Collect tool calls and failed tool calls per MCP server.
        Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            calls = GaugeMetricFamily(
                "librechat_mcp_tool_calls_per_server",
                "Number of MCP tool calls per MCP server",
                labels=["server"],
            )
            errors = GaugeMetricFamily(
                "librechat_mcp_tool_call_errors_per_server",
                "Number of failed MCP tool calls per MCP server",
                labels=["server"],
            )

            def per_server(per_tool):
                counts = {}
                for tool, count in per_tool.items():
                    if MCP_DELIMITER in tool:
                        server = tool.split(MCP_DELIMITER)[-1]
                        counts[server] = counts.get(server, 0) + count
                return counts

            server_calls = per_server(self._tool_cache['per_tool'])
            server_errors = per_server(self._tool_cache['errors_per_tool'])
            for server, count in server_calls.items():
                calls.add_metric([server], count)
                errors.add_metric([server], server_errors.get(server, 0))
            yield calls
            yield errors
        except Exception as e:
            logger.exception("Error collecting MCP tool calls per server: %s", e)

    def collect_tool_success_rate_per_tool(self):
        """
        Collect success rate percentage (0-100) per tool.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            total_per_tool = self._tool_cache['per_tool']
            errors_per_tool = self._tool_cache['errors_per_tool']
            unknown_per_tool = self._tool_cache['unknown_per_tool']

            metric = GaugeMetricFamily(
                "librechat_tool_success_rate_per_tool",
                "Success rate percentage per tool (0-100), over the calls where the model had the tool",
                labels=["tool_name"],
            )

            # Calls to a tool the model was not given never ran, so they are
            # left out. A name that only ever came up that way gets no rate.
            for tool, total_calls in total_per_tool.items():
                ran = total_calls - unknown_per_tool.get(tool, 0)
                if ran <= 0:
                    continue
                errors = errors_per_tool.get(tool, 0)
                success_rate = (ran - errors) / ran * 100
                metric.add_metric([tool], success_rate)
                logger.debug(
                    "Success rate for %s: %.2f%% (%d/%d)",
                    tool, success_rate, ran - errors, ran
                )

            yield metric
        except Exception as e:
            logger.exception("Error collecting tool success rate: %s", e)

    def collect_tool_calls_5m(self):
        """
        Collect number of tool calls in the last 5 minutes.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            calls_5m = self._tool_cache['calls_5m']
            logger.debug("Tool calls in last 5 minutes: %s", calls_5m)

            yield GaugeMetricFamily(
                "librechat_tool_calls_5m",
                "Number of tool calls in the last 5 minutes",
                value=calls_5m,
            )
        except Exception as e:
            logger.exception("Error collecting tool calls in last 5 minutes: %s", e)

    def collect_tool_calls_per_tool_5m(self):
        """
        Collect number of tool calls per tool in the last 5 minutes.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            data = self._tool_cache['per_tool_5m']

            metric = GaugeMetricFamily(
                "librechat_tool_calls_per_tool_5m",
                "Number of tool calls per tool in the last 5 minutes",
                labels=["tool_name"],
            )

            for tool, count in data.items():
                metric.add_metric([tool], count)
                logger.debug("Tool calls in last 5 minutes for %s: %s", tool, count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting tool calls per tool in last 5 minutes: %s", e)

    def collect_tool_call_errors_5m(self):
        """
        Collect number of failed tool calls in the last 5 minutes.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            errors_5m = self._tool_cache['errors_5m']
            logger.debug("Tool call errors in last 5 minutes: %s", errors_5m)

            yield GaugeMetricFamily(
                "librechat_tool_call_errors_5m",
                "Number of failed tool calls in the last 5 minutes",
                value=errors_5m,
            )
        except Exception as e:
            logger.exception("Error collecting tool call errors in last 5 minutes: %s", e)

    def collect_tool_call_unknown_tools_5m(self):
        """
        Collect the number of calls to a tool the model was not given in the
        last 5 minutes.
        Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            unknown_5m = self._tool_cache['unknown_5m']
            logger.debug("Calls to unknown tools in last 5 minutes: %s", unknown_5m)

            yield GaugeMetricFamily(
                "librechat_tool_call_unknown_tools_5m",
                "Number of calls to a tool the model was not given in the last 5 minutes",
                value=unknown_5m,
            )
        except Exception as e:
            logger.exception("Error collecting calls to unknown tools in last 5 minutes: %s", e)

    def collect_tool_call_empty_outputs_per_tool_5m(self):
        """
        Collect number of tool calls per tool in the last 5 minutes whose output
        is empty, such as a web search that returned no results.
        Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            data = self._tool_cache['empty_outputs_per_tool_5m']

            metric = GaugeMetricFamily(
                "librechat_tool_call_empty_outputs_per_tool_5m",
                "Number of tool calls per tool with an empty output in the last 5 minutes",
                labels=["tool_name"],
            )

            for tool, count in data.items():
                metric.add_metric([tool], count)
                logger.debug("Empty tool outputs in last 5 minutes for %s: %s", tool, count)

            yield metric
        except Exception as e:
            logger.exception("Error collecting empty tool outputs in last 5 minutes: %s", e)

    def collect_messages_with_tools(self):
        """
        Collect total number of messages that contain tool calls.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            messages_with_tools = self._tool_cache['messages_with_tools']
            logger.debug("Messages with tool calls: %s", messages_with_tools)

            yield GaugeMetricFamily(
                "librechat_messages_with_tools_total",
                "Total number of messages containing tool calls",
                value=messages_with_tools,
            )
        except Exception as e:
            logger.exception("Error collecting messages with tools: %s", e)

    def collect_active_tool_users(self):
        """
        Collect number of unique users using tools in the last 5 minutes.
        OPTIMIZED: Uses cached data from _fetch_all_tool_metrics
        """
        try:
            if self._tool_cache is None:
                self._fetch_all_tool_metrics()

            active_users = self._tool_cache['active_tool_users']
            logger.debug("Active tool users in last 5 minutes: %s", active_users)

            yield GaugeMetricFamily(
                "librechat_active_tool_users",
                "Number of unique users using tools in the last 5 minutes",
                value=active_users,
            )
        except Exception as e:
            logger.exception("Error collecting active tool users: %s", e)

    @staticmethod
    def _parse_usage_windows(spec):
        """
        Parse a comma-separated window list such as "1d,7d,30d" (units h and d)
        into [(label, timedelta)], shortest first. Invalid entries are skipped.
        """
        windows = []
        for item in (part.strip() for part in spec.split(",")):
            match = re.fullmatch(r"([1-9]\d*)([hd])", item)
            if not match:
                if item:
                    logger.warning("Ignoring invalid USAGE_WINDOWS entry %r (expected e.g. 12h or 7d)", item)
                continue
            amount = int(match.group(1))
            windows.append((item, timedelta(hours=amount) if match.group(2) == "h" else timedelta(days=amount)))
        return sorted(windows, key=lambda window: window[1])

    def _model_class(self, model):
        """Return "external" or "local" for a model, or "unclassified" without EXTERNAL_MODEL_REGEX."""
        if self.external_model_regex is None:
            return "unclassified"
        return "external" if self.external_model_regex.search(model) else "local"

    def collect_usage_window_metrics(self):
        """Yield the usage window metrics."""
        yield from self._collect_slow("usage window", self._build_usage_window_metrics)

    def _collect_slow(self, group, build):
        """
        Yield the metrics of build(), recomputed at most every USAGE_METRICS_TTL
        seconds (on every collection when the cache is disabled).
        """
        now = time.time()
        cached = self._slow_caches.get(group)
        if not self.cache_enabled or cached is None or now - cached[0] >= self.usage_metrics_ttl:
            try:
                cached = (now, list(build()))
            except Exception as e:
                logger.exception("Error collecting %s metrics: %s", group, e)
                self._slow_caches.pop(group, None)
                return
            self._slow_caches[group] = cached
        yield from cached[1]

    def _build_usage_window_metrics(self):
        """
        Collect users, answers, tokens and credits per model over each rolling window.

        Users, tokens and credits come from the transactions collection, which
        records the model that actually ran, for agents too. Answers come from the
        messages collection, where an agent's answers carry the agent id; those are
        mapped to the agent's current model.
        """
        # PyMongo returns naive UTC datetimes, so compare against naive UTC.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        starts = [(label, now - delta) for label, delta in self.usage_windows]
        oldest = starts[-1][1]

        def per_window(value, prefix="w", date="$createdAt"):
            """$group accumulators that sum value once for every window a document falls in."""
            return {
                f"{prefix}{i}": {"$sum": {"$cond": [{"$gte": [date, start]}, value, 0]}}
                for i, (_, start) in enumerate(starts)
            }

        def add(sums, key, row, prefix="w"):
            """Add the per_window sums of row to sums[key]."""
            values = sums.setdefault(key, [0] * len(starts))
            for i in range(len(starts)):
                values[i] += row[f"{prefix}{i}"]

        def gauge(name, documentation, labels, sums):
            """A gauge with one sample per window for every key of sums, the values of labels."""
            metric = GaugeMetricFamily(name, documentation, labels=["window", *labels])
            for key, values in sums.items():
                for i, (label, _) in enumerate(starts):
                    metric.add_metric([label, *key], values[i])
            return metric

        existing = set(self.db.list_collection_names())
        chat_requests = {"createdAt": {"$gte": oldest}, "context": {"$in": CHAT_CONTEXTS}}
        transactions = self.db["transactions"]

        # A user used a model within a window if their latest request to it falls
        # inside, so one grouping answers every window.
        users = [{} for _ in starts]  # per window: user -> [used local, used external]
        for row in transactions.aggregate([
            {"$match": {**chat_requests, "tokenType": "prompt"}},
            {"$group": {"_id": {"user": "$user", "model": "$model"}, "last": {"$max": "$createdAt"}}},
        ]):
            external = self._model_class(row["_id"].get("model") or "unknown") == "external"
            for i, (_, start) in enumerate(starts):
                if row["last"] >= start:
                    used = users[i].setdefault(row["_id"].get("user"), [False, False])
                    used[1 if external else 0] = True

        unique_users = GaugeMetricFamily(
            "librechat_window_unique_users",
            "Number of unique users with at least one chat request in the rolling window",
            labels=["window"],
        )
        for i, (label, _) in enumerate(starts):
            unique_users.add_metric([label], len(users[i]))
        yield unique_users

        if self.external_model_regex is not None:
            users_by_class = GaugeMetricFamily(
                "librechat_window_users_by_model_class",
                "Number of unique users in the rolling window by the model classes they used",
                labels=["window", "usage"],
            )
            for i, (label, _) in enumerate(starts):
                counts = {"local_only": 0, "external_only": 0, "both": 0}
                for used_local, used_external in users[i].values():
                    if used_local and used_external:
                        counts["both"] += 1
                    elif used_external:
                        counts["external_only"] += 1
                    else:
                        counts["local_only"] += 1
                for usage, count in counts.items():
                    users_by_class.add_metric([label, usage], count)
            yield users_by_class

        agent_models = {
            agent.get("id"): agent.get("model")
            for agent in self.db["agents"].find({}, {"id": 1, "model": 1})
        }
        answers = {}     # (model, class) -> per window
        unfinished = {}  # (model, class) -> per window
        for row in self.messages_collection.aggregate([
            {"$match": {"createdAt": {"$gte": oldest}, "isCreatedByUser": False, **NOT_ERROR_MESSAGE}},
            {"$group": {
                "_id": {"endpoint": "$endpoint", "model": "$model"},
                **per_window(1),
                **per_window({"$cond": [{"$eq": ["$unfinished", True]}, 1, 0]}, "unfinished"),
            }},
        ]):
            model = row["_id"].get("model") or "unknown"
            if row["_id"].get("endpoint") == "agents" or model.startswith("agent_"):
                model = agent_models.get(model) or "unknown"
            key = (model, self._model_class(model))
            add(answers, key, row)
            add(unfinished, key, row, "unfinished")

        yield gauge(
            "librechat_window_answers_per_model",
            "Number of assistant answers (without errors) per model in the rolling window",
            ["model", "class"], answers,
        )
        yield gauge(
            "librechat_window_unfinished_answers_per_model",
            "Number of assistant answers (without errors) per model in the rolling window "
            "that were stopped before they finished",
            ["model", "class"], unfinished,
        )

        # One pass over every charged request: tokens and prompt-cache tokens of
        # chat requests, credits of all of them, background tasks included.
        # Charges are stored as negative amounts; credit refills are left out.
        tokens = {}      # (model, class, type) -> per window
        cache = {}       # (model, class, type) -> per window
        background = {}  # (model, class, context, type) -> per window
        credits = {}     # (model, class, context, type) -> per window
        for row in transactions.aggregate([
            {"$match": {"createdAt": {"$gte": oldest}, "tokenType": {"$in": ["prompt", "completion"]}}},
            {"$group": {
                "_id": {"model": "$model", "tokenType": "$tokenType", "context": "$context"},
                **per_window({"$abs": "$rawAmount"}, "tokens"),
                **per_window({"$abs": {"$ifNull": ["$readTokens", 0]}}, "read"),
                **per_window({"$abs": {"$ifNull": ["$writeTokens", 0]}}, "write"),
                **per_window({"$abs": {"$ifNull": ["$tokenValue", 0]}}, "credits"),
            }},
        ]):
            model = row["_id"].get("model") or "unknown"
            model_class = self._model_class(model)
            context = row["_id"].get("context") or "unknown"
            is_prompt = row["_id"]["tokenType"] == "prompt"
            token_type = "input" if is_prompt else "output"
            add(credits, (model, model_class, context, token_type), row, "credits")
            if context not in CHAT_CONTEXTS:
                add(background, (model, model_class, context, token_type), row, "tokens")
                continue
            add(tokens, (model, model_class, token_type), row, "tokens")
            if is_prompt:
                add(cache, (model, model_class, "read"), row, "read")
                add(cache, (model, model_class, "write"), row, "write")

        yield gauge(
            "librechat_window_tokens_per_model",
            "Number of tokens of chat requests per model in the rolling window",
            ["model", "class", "type"], tokens,
        )
        yield gauge(
            "librechat_window_cache_tokens_per_model",
            "Number of input tokens of chat requests read from or written to the prompt cache "
            "per model in the rolling window",
            ["model", "class", "type"], cache,
        )
        yield gauge(
            "librechat_window_background_tokens_per_model",
            "Number of tokens of background requests (title generation, summarization, image "
            "generation, ...) per model and transaction context in the rolling window",
            ["model", "class", "context", "type"], background,
        )
        yield gauge(
            "librechat_window_credits_per_model",
            "Credits charged per model, transaction context and token type in the rolling window "
            "(1,000,000 credits = 1 USD)",
            ["model", "class", "context", "type"], credits,
        )

        # Requests rejected before generation (e.g. no credits left) store the
        # reason as JSON in the message text: {"type": "token_balance", ...}.
        rejected = {}  # (reason,) -> per window
        for message in self.messages_collection.find(
            {"createdAt": {"$gte": oldest}, "error": True}, {"text": 1, "createdAt": 1}
        ):
            values = rejected.setdefault((rejection_reason(message.get("text")),), [0] * len(starts))
            for i, (_, start) in enumerate(starts):
                if message["createdAt"] >= start:
                    values[i] += 1
        yield gauge(
            "librechat_window_rejected_requests",
            "Number of requests rejected before generation per reason in the rolling window",
            ["reason"], rejected,
        )

        new_users = {(): [0] * len(starts)}
        for row in self.db["users"].aggregate([
            {"$match": {"createdAt": {"$gte": oldest}}},
            {"$group": {"_id": None, **per_window(1)}},
        ]):
            add(new_users, (), row)
        yield gauge(
            "librechat_window_new_users",
            "Number of users who registered in the rolling window",
            [], new_users,
        )

        if "agentapikeys" in existing:
            keys_used = {(): [0] * len(starts)}
            for row in self.db["agentapikeys"].aggregate([
                {"$match": {"lastUsedAt": {"$gte": oldest}}},
                {"$group": {"_id": None, **per_window(1, date="$lastUsedAt")}},
            ]):
                add(keys_used, (), row)
            yield gauge(
                "librechat_window_agent_api_keys_used",
                "Number of agent API keys last used in the rolling window",
                [], keys_used,
            )

        if "scheduleruns" in existing:
            schedule_runs = {}  # (status,) -> per window
            for row in self.db["scheduleruns"].aggregate([
                {"$match": {"createdAt": {"$gte": oldest}}},
                {"$group": {"_id": "$status", **per_window(1)}},
            ]):
                add(schedule_runs, (row["_id"] or "unknown",), row)
            yield gauge(
                "librechat_window_schedule_runs",
                "Number of scheduled chat runs per status in the rolling window",
                ["status"], schedule_runs,
            )

    def _build_feature_metrics(self):
        """
        Collect how much features such as memories, agents and skills are used.
        A collection the LibreChat version does not have yields no metric.
        """
        existing = set(self.db.list_collection_names())
        for name, collection, documentation in FEATURE_COUNTS:
            if collection in existing:
                yield GaugeMetricFamily(name, documentation, value=self.db[collection].estimated_document_count())

        if "memoryentries" in existing:
            result = list(self.db["memoryentries"].aggregate([{"$group": {"_id": "$userId"}}, {"$count": "count"}]))
            yield GaugeMetricFamily(
                "librechat_memory_users",
                "Number of users with at least one memory entry",
                value=result[0]["count"] if result else 0,
            )

        if "agents" in existing:
            categories = {}
            for row in self.db["agents"].aggregate([{"$group": {"_id": "$category", "count": {"$sum": 1}}}]):
                category = row["_id"] or "uncategorized"
                categories[category] = categories.get(category, 0) + row["count"]
            agents = GaugeMetricFamily("librechat_agents_total", "Number of agents per category", labels=["category"])
            for category, count in categories.items():
                agents.add_metric([str(category)], count)
            yield agents

        if "conversations" in existing:
            yield GaugeMetricFamily(
                "librechat_temporary_conversations",
                "Number of temporary conversations stored in the database",
                value=self.db["conversations"].count_documents(TEMPORARY_CONVERSATION),
            )

    def collect_balance_users(self):
        """
        Collect number of users per balance state: exhausted (no credits left), low
        (below LOW_BALANCE_FRACTION of the refill amount) or ok.
        """
        try:
            if "balances" not in self.db.list_collection_names():
                return
            credits = {"$ifNull": ["$tokenCredits", 0]}
            low_limit = {"$multiply": [{"$ifNull": ["$refillAmount", 0]}, LOW_BALANCE_FRACTION]}
            result = list(self.db["balances"].aggregate([{"$group": {
                "_id": None,
                "total": {"$sum": 1},
                "exhausted": {"$sum": {"$cond": [{"$lte": [credits, 0]}, 1, 0]}},
                "low": {"$sum": {"$cond": [{"$and": [{"$gt": [credits, 0]}, {"$lt": [credits, low_limit]}]}, 1, 0]}},
            }}]))
            counts = result[0] if result else {"total": 0, "exhausted": 0, "low": 0}
            metric = GaugeMetricFamily(
                "librechat_balance_users",
                "Number of users per balance state (exhausted, low, ok)",
                labels=["state"],
            )
            metric.add_metric(["exhausted"], counts["exhausted"])
            metric.add_metric(["low"], counts["low"])
            metric.add_metric(["ok"], counts["total"] - counts["exhausted"] - counts["low"])
            yield metric
        except Exception as e:
            logger.exception("Error collecting balance users: %s", e)


if __name__ == "__main__":
    # Get MongoDB URI and Prometheus port from environment variables
    mongodb_uri = os.getenv("MONGODB_URI", "mongodb://mongodb:27017/")

    # Get cache TTL from environment (default: 60 seconds)
    cache_ttl = int(os.getenv("METRICS_CACHE_TTL", "60"))

    port = 8000

    collector = LibreChatMetricsCollector(mongodb_uri, cache_ttl=cache_ttl)

    # Start the background collection thread BEFORE registering with the
    # Prometheus registry.  This lets the cache begin warming immediately so
    # the first scrape is more likely to be served from cache rather than
    # returning empty metrics during the warm-up window.
    collector._start_background_collection()

    REGISTRY.register(collector)

    logger.info("Starting server on port %i", port)

    root = Resource()
    metrics = MetricsResource()
    root.putChild(b"", metrics)
    root.putChild(b"metrics", metrics)

    reactor.listenTCP(port, Site(root))
    reactor.run()
