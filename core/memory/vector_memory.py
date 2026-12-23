"""ChromaDB向量存储（工业级）

VectorMemoryStore 单例类：
- 线程安全，批量缓冲写入（10条或30秒自动flush）
- PersistentClient + Settings(anonymized_telemetry=False)
- 集合：long_term_memory
- category 支持：general / fact / preference / experience
- 可配置 embedding 模型：
  - bge-small-zh-v1.5: 智源小模型，快速
  - bge-base-zh-v1.5: 智源标准模型
  - bge-large-zh-v1.5: 智源大模型，高性能
  - bge-m3: 智源多语言多任务模型
  - qwen3-embedding: 阿里巴巴通义千问最新模型
  - local: 本地哈希 Embedding（备选方案，无语义）
"""

import os

os.environ["CHROMADB_TELEMETRY_DISABLED"] = "1"

import logging

# 禁用 posthog 遥测，避免 chromadb 0.5.4 与 posthog 7.x API 不兼容
# chromadb 用 posthog.capture(user_id, event, props) 3个位置参数
# posthog 7.x 只接受 capture(event, **kwargs) 1个位置参数
try:
    import posthog
    posthog.disabled = True
    _orig_capture = posthog.capture
    def _patched_capture(*args, **kwargs):
        if posthog.disabled:
            return None
        return _orig_capture(*args, **kwargs)
    posthog.capture = _patched_capture
except (ImportError, AttributeError):
    pass

import math
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from ..paths import data_path
import chromadb
from chromadb.config import Settings

logger = logging.getLogger(__name__)

# ─── Embedding 模型配置 ────────────────────────────────────────────────────────
# 设置环境变量 EMBEDDING_MODEL 来选择模型
# 可选值: bge-small-zh-v1.5, bge-base-zh-v1.5, bge-large-zh-v1.5, bge-m3, qwen3, local
_EMBEDDING_MODEL_NAME = os.environ.get("EMBEDDING_MODEL", "local")
_EMBEDDING_DEVICE = os.environ.get("EMBEDDING_DEVICE", "cpu")
_EMBEDDING_BATCH_SIZE = 32

# 模型映射配置
_MODEL_CONFIGS = {
    "bge-small-zh-v1.5": {
        "model_name": "BAAI/bge-small-zh-v1.5",
        "dim": 512,
        "description": "智源小模型，快速轻量",
    },
    "bge-base-zh-v1.5": {
        "model_name": "BAAI/bge-base-zh-v1.5",
        "dim": 768,
        "description": "智源标准模型，平衡性能",
    },
    "bge-large-zh-v1.5": {
        "model_name": "BAAI/bge-large-zh-v1.5",
        "dim": 1024,
        "description": "智源大模型，高性能",
    },
    "bge-m3": {
        "model_name": "BAAI/bge-m3",
        "dim": 1024,
        "description": "智源多语言多任务模型",
    },
    "qwen3": {
        "model_name": "Alibaba-NLP/gte-Qwen3-7B-instruct",
        "dim": 4096,
        "description": "阿里巴巴通义千问最新模型",
    },
    "local": {"model_name": "local", "dim": 768, "description": "本地哈希 Embedding 备选方案（无语义，仅用于离线/无网络环境）"},
}


class LocalEmbeddingFunction:
    """本地固定维度哈希 Embedding（离线，永不联网，无语义）

    使用 hashing trick 将任意 token 映射到固定 768 维向量的位置。
    - 无需网络，无需 sklearn，无需任何模型权重
    - 仅做位置哈希，没有语义相似度能力（同义词、反义词、近义词都视为无关）
    - 维度始终 768，ChromaDB 兼容
    - 支持中英文混合（按 \\w 切词）
    - 输出已 L2 归一化
    - 仅作为离线/无网络环境的占位实现，生产请用真实 embedding 服务
    """

    DIM = 768

    def __init__(self):
        self._dimension = self.DIM

    @staticmethod
    def name() -> str:
        return "local"

    def get_config(self) -> Dict[str, Any]:
        return {"dim": self.DIM}

    @staticmethod
    def build_from_config(config: Dict[str, Any]) -> 'LocalEmbeddingFunction':
        return LocalEmbeddingFunction()

    def validate_config(self, config: Dict[str, Any]) -> None:
        pass

    def validate_config_update(self, old_config: Dict[str, Any], new_config: Dict[str, Any]) -> None:
        pass

    def supported_spaces(self) -> List[str]:
        return ["cosine", "l2", "ip"]

    def default_space(self) -> str:
        return "cosine"

    @property
    def dimensionality(self) -> int:
        return self.DIM

    def _tokenize(self, text: str) -> List[str]:
        return re.findall(r"[\w]+", text.lower())

    def _hash_token(self, token: str) -> int:
        """将 token 哈希到 [0, DIM-1] 范围内的多个位置。"""
        h = hash(token) & 0x7FFFFFFF
        return h % self.DIM

    def _hash_sign(self, token: str) -> int:
        """为 token 生成符号（正/负），让向量有正有负。"""
        h = hash("sign_" + token) & 0x1
        return 1 if h == 0 else -1

    def __call__(self, input):
        if input is None:
            return []
        if not isinstance(input, list):
            input = [input]
        if not input:
            return []
        vectors = []
        for text in input:
            if not isinstance(text, str):
                text = str(text)
            vec = [0.0] * self.DIM
            tokens = self._tokenize(text)
            if not tokens:
                vectors.append(vec)
                continue
            for token in tokens:
                idx = self._hash_token(token)
                sgn = self._hash_sign(token)
                vec[idx] += sgn
            # L2 normalize
            norm = math.sqrt(sum(x * x for x in vec))
            if norm > 0:
                vec = [x / norm for x in vec]
            vectors.append(vec)
        return vectors

    def embed_query(self, input=None, text=None, **kwargs):
        t = input if input is not None else text
        if isinstance(t, list):
            return self(t)
        return self([t]) if t else [[0.0] * self.DIM]

    def get_dimension(self) -> int:
        return self.DIM


class SentenceTransformerEmbeddingFunction:
    """Sentence-Transformers Embedding 函数封装（适配 ChromaDB API）

    支持多种优秀的中文embedding模型：
    - BGE系列（智源研究院）: bge-small-zh-v1.5, bge-base-zh-v1.5, bge-large-zh-v1.5, bge-m3
    - Qwen3系列（阿里巴巴）: qwen3
    - 中文语义embedding效果出色
    - 完全免费商用
    """

    def __init__(
        self,
        model_type: str = _EMBEDDING_MODEL_NAME,
        device: str = _EMBEDDING_DEVICE,
        normalize_embeddings: bool = True,
        batch_size: int = _EMBEDDING_BATCH_SIZE,
    ):
        self.model_type = model_type
        self.device = device
        self.normalize_embeddings = normalize_embeddings
        self.batch_size = batch_size
        self._model = None
        self._max_seq_length = 512

        # 获取模型配置
        self.model_config = _MODEL_CONFIGS.get(
            model_type, _MODEL_CONFIGS["bge-small-zh-v1.5"]
        )
        self.model_name = self.model_config["model_name"]

    def _load_model(self):
        """延迟加载模型"""
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer

                logger.info(
                    f"正在加载模型: {self.model_name} ({self.model_config['description']})..."
                )
                self._model = SentenceTransformer(
                    self.model_name,
                    device=self.device,
                    cache_folder=os.path.expanduser("~/.cache/embedding_models"),
                )
                self._model.max_seq_length = self._max_seq_length
                actual_dim = self._model.get_sentence_embedding_dimension()
                logger.info(
                    f"模型加载成功！设备: {self.device}, 输出维度: {actual_dim}"
                )
            except Exception as e:
                logger.error(f"模型加载失败: {e}, 回退到本地哈希方案")
                raise

    def __call__(self, input):
        if input is None:
            return []
        if not isinstance(input, list):
            input = [input]
        if not input:
            return []

        try:
            self._load_model()
            embeddings = self._model.encode(
                input,
                batch_size=self.batch_size,
                normalize_embeddings=self.normalize_embeddings,
                show_progress_bar=False,
                convert_to_numpy=True,
            )
            return embeddings.tolist()
        except Exception as e:
            logger.error(f"Embedding 生成失败: {e}")
            # 回退到本地哈希
            logger.info("回退到本地哈希方案")
            local_embed = LocalEmbeddingFunction()
            return local_embed(input)

    def embed_query(self, input=None, text=None, **kwargs):
        t = input if input is not None else text
        if isinstance(t, list):
            return self(t)
        return self([t]) if t else [[0.0] * self.model_config["dim"]]

    @property
    def dimensionality(self) -> int:
        return self.model_config["dim"]

    def get_config(self) -> Dict[str, Any]:
        return {"model_type": self.model_type, "dim": self.model_config["dim"]}

    @staticmethod
    def name() -> str:
        return "sentence_transformer"

    @staticmethod
    def build_from_config(config: Dict[str, Any]) -> 'SentenceTransformerEmbeddingFunction':
        return SentenceTransformerEmbeddingFunction(model_type=config.get("model_type", "bge-small-zh-v1.5"))

    def validate_config(self, config: Dict[str, Any]) -> None:
        pass

    def validate_config_update(self, old_config: Dict[str, Any], new_config: Dict[str, Any]) -> None:
        pass

    def supported_spaces(self) -> List[str]:
        return ["cosine", "l2", "ip"]

    def default_space(self) -> str:
        return "cosine"

    def get_dimension(self) -> int:
        """获取 embedding 向量维度"""
        return self.model_config["dim"]


_bge_embedding_function = None


def get_bge_embedding_function():
    """获取全局 embedding 函数单例（支持多种中文embedding模型）

    根据环境变量 EMBEDDING_MODEL 选择：
    - bge-small-zh-v1.5: 智源小模型（默认，快速）
    - bge-base-zh-v1.5: 智源标准模型
    - bge-large-zh-v1.5: 智源大模型
    - bge-m3: 智源多语言模型
    - qwen3: 阿里巴巴通义千问
    - local: 本地哈希备选方案

    所有模型均免费商用！
    """
    global _bge_embedding_function
    if _bge_embedding_function is None:
        model_type = _EMBEDDING_MODEL_NAME.lower()

        if model_type == "local":
            logger.info("使用本地 哈希 Embedding")
            _bge_embedding_function = LocalEmbeddingFunction()
        else:
            try:
                config = _MODEL_CONFIGS.get(model_type)
                if config:
                    logger.info(f"正在初始化 {config['description']}...")
                    _bge_embedding_function = SentenceTransformerEmbeddingFunction(
                        model_type=model_type
                    )
                else:
                    logger.warning(
                        f"未知模型类型: {model_type}, 使用默认 bge-small-zh-v1.5"
                    )
                    _bge_embedding_function = SentenceTransformerEmbeddingFunction(
                        model_type="bge-small-zh-v1.5"
                    )
            except Exception as e:
                logger.error(
                    f"加载 Sentence-Transformers 模型失败: {e}, 回退到本地哈希"
                )
                _bge_embedding_function = LocalEmbeddingFunction()
    return _bge_embedding_function


# ─── 支持的记忆类别 ──────────────────────────────────────────────────────────
VALID_CATEGORIES = {"general", "fact", "preference", "experience", "insight", "pitfall"}

# ── 阶段 4 单源账本: 级联删 fact_id 全局清单(账本删条 → 向量副本一并删) ─────
# user_profile / agent_notes 的 pending_vector_deletes 都汇入这里,
# VectorMemoryStore 在 flush / 就绪 / atexit 时消费, 治幽灵向量。
_pending_cascade_deletes: Optional[set] = None
_cascade_lock: Optional[threading.Lock] = None


def _ensure_cascade_globals() -> None:
    global _pending_cascade_deletes, _cascade_lock
    if _pending_cascade_deletes is None:
        _pending_cascade_deletes = set()
    if _cascade_lock is None:
        _cascade_lock = threading.Lock()


def get_pending_cascade_deletes() -> set:
    """获取挂起的级联删 fact_id 清单(账本删条登记, 供 flush/atexit 消费)"""
    _ensure_cascade_globals()
    return _pending_cascade_deletes


class VectorMemoryStore:
    """ChromaDB 向量记忆存储（线程安全单例）"""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, persist_dir: str = None):
        """线程安全单例初始化。

        根因修复 (批量测试隔离 flake): __new__ 先把实例缓存进 _instance,
        若 init 中途失败 (chroma 锁竞争/IO), 旧实现 _initialized 已在开头置 True,
        半初始化对象被永久缓存, 之后所有构造静默早退 (缺 _atexit_registered 等属性)
        → 批量测试偶红。现在: 持 _lock 跑完整个 init 成功才置 _initialized=True;
        失败保持 False, 下一次构造自动重试 (资源重新分配, 旧引用被替换)。
        """
        if self._initialized:
            return
        with type(self)._lock:
            if self._initialized:
                return

            self.persist_dir = persist_dir or os.environ.get(
                "VECTOR_DB_PATH",
                (
                    "/Volumes/xiaaolei/ai-agent-data/vector_db"
                    if os.path.exists("/Volumes/xiaaolei")
                    else str(data_path("vector_db"))
                ),
            )
            os.makedirs(self.persist_dir, exist_ok=True)

            self._client = chromadb.PersistentClient(
                path=self.persist_dir,
                settings=Settings(anonymized_telemetry=False),
            )
            self._collection = None
            # ponytail: 嵌入模型在后台线程初始化，不阻塞启动
            self._embedding_ready = False
            self._collection_ready_event = threading.Event()

            # 批量写入缓冲区（必须在 _start_embedding_init 之前分配，防线程竞争）
            self._memory_buffer: List[tuple] = []
            self._buffer_lock = threading.Lock()
            self._last_flush_time = time.time()
            self._buffer_size = 10
            self._flush_interval = 30  # 秒

            # 阶段 4 单源账本: atexit 兜底 — 进程退出前把缓冲里的写全部落盘,
            # 治 fire-and-forget 丢(此前缓冲没到 10 条阈值/进程就退出, 写全丢)
            self._atexit_registered = False

            self._start_embedding_init()

            # 定时备份配置
            self._backup_enabled = True
            self._backup_interval = 86400  # 24小时（秒）
            self._last_backup_time = time.time()
            self._backup_thread = None

            logger.info("VectorMemoryStore 初始化完成, persist_dir=%s", self.persist_dir)

            # 启动定时备份线程
            if self._backup_enabled:
                self._start_backup_scheduler()

            # 阶段 4 单源账本: 注册 atexit 兜底 — 正常退出前把缓冲写全落盘
            # + 消费级联删清单, 治 fire-and-forget 丢 + 幽灵向量残留
            self._atexit_registered = False
            try:
                import atexit

                def _atexit_flush():
                    try:
                        self._flush_buffer()
                        self._drain_pending_deletes()
                        logger.info("atexit: 向量缓冲已落盘 + 级联删已消费")
                    except Exception as e:
                        logger.debug("atexit flush 失败: %s", e)

                atexit.register(_atexit_flush)
                self._atexit_registered = True
                logger.info("VectorMemoryStore atexit 兜底已注册")
            except Exception as e:
                logger.debug("atexit 注册失败: %s", e)

            # 成功标记放最后 — 中途任何异常都保持 False, 下次构造自动重试
            self._initialized = True

    def _start_backup_scheduler(self):
        """启动定时备份调度器"""
        self._backup_stop = threading.Event()

        def backup_scheduler():
            while not self._backup_stop.is_set():
                # 使用 Event.wait() 替代 sleep，支持优雅关闭
                if self._backup_stop.wait(timeout=60):
                    break

                # 检查是否需要备份
                if time.time() - self._last_backup_time >= self._backup_interval:
                    try:
                        logger.info("执行定时备份...")
                        self.backup_memory()
                        self._last_backup_time = time.time()
                        logger.info("定时备份完成")
                    except Exception as e:
                        logger.error("定时备份失败: %s", e)

        self._backup_thread = threading.Thread(target=backup_scheduler, daemon=True)
        self._backup_thread.start()
        logger.info("定时备份调度器已启动 (间隔=%d秒)", self._backup_interval)

    def shutdown(self):
        """优雅关闭备份线程"""
        self._backup_enabled = False
        if hasattr(self, "_backup_stop"):
            self._backup_stop.set()
        if hasattr(self, "_backup_thread") and self._backup_thread.is_alive():
            self._backup_thread.join(timeout=10)
            if self._backup_thread.is_alive():
                logger.warning("备份线程未能在10秒内结束")
            else:
                logger.info("备份线程已优雅关闭")

    # ── 集合初始化 ───────────────────────────────────────────────────────────
    def _ensure_collection(self):
        """同步初始化 ChromaDB 集合（会在首次时加载 embedding 模型）

        单独暴露供后台线程调用。如果调用时模型还未就绪，
        会同步等待模型下载完成。业务代码应使用 _start_embedding_init。
        """
        try:
            embed_fn = get_bge_embedding_function()
            try:
                self._collection = self._client.get_collection(
                    name="long_term_memory",
                    embedding_function=embed_fn,
                )
                logger.info("ChromaDB 集合 long_term_memory 已存在")
            except Exception:
                self._collection = self._client.get_or_create_collection(
                    name="long_term_memory",
                    embedding_function=embed_fn,
                )
                logger.info("ChromaDB 集合 long_term_memory 已创建")
            self._embedding_ready = True
            self._collection_ready_event.set()
            logger.info("ChromaDB 集合 long_term_memory 就绪")
        except Exception as e:
            logger.error("ChromaDB sentence-transformer 初始化失败: %s", e)
            # 回退到本地 哈希
            try:
                from core.memory.vector_memory import LocalEmbeddingFunction
                embed_fn = LocalEmbeddingFunction()
                self._collection = self._client.get_or_create_collection(
                    name="long_term_memory",
                    embedding_function=embed_fn,
                )
                self._embedding_ready = True
                self._collection_ready_event.set()
                logger.info("ChromaDB 使用本地 哈希 降级成功")
            except Exception as e2:
                logger.error("ChromaDB 哈希 降级也失败: %s", e2)
                self._collection = None

    def wait_for_collection(self, timeout: float = 10.0) -> bool:
        """等待集合就绪（后台线程初始化完成）

        Args:
            timeout: 最大等待秒数

        Returns:
            True 如果集合已就绪，False 超时
        """
        return self._collection_ready_event.wait(timeout=timeout)

    def _start_embedding_init(self):
        """后台线程：异步加载 embedding 模型，不阻塞服务启动

        线程运行期间 add_memory / search_memories 会静默跳过
        （短期记忆正常工作）。缓冲中的写入会在集合就绪后
        由 _flush_buffer 清空。
        """
        def _init_worker():
            self._ensure_collection()
            # 集合就绪后刷入缓冲中的待写入数据
            self._flush_buffer()

        t = threading.Thread(target=_init_worker, daemon=True, name="embedding-init")
        t.start()
        logger.debug("后台 embedding 初始化线程已启动")

    # ── 写入 ─────────────────────────────────────────────────────────────────
    def add_memory(
        self,
        user_id,
        content: str,
        category: str = "general",
        metadata: Dict[str, Any] = None,
    ) -> Optional[str]:
        """添加一条记忆（缓冲写入）

        Args:
            user_id:   用户ID
            content:   记忆内容
            category:  general / fact / preference / experience
            metadata:  额外元数据

        Returns:
            memory_id 或 None
        """
        if not self._collection:
            logger.warning("集合未就绪，无法添加记忆")
            return None

        content = str(content)  # ponytail: 确保 str，避免 int 传入 ChromaDB 导致 len() 失败

        if category not in VALID_CATEGORIES:
            logger.warning("无效 category=%s, 将使用 general", category)
            category = "general"

        memory_id = f"mem_{user_id}_{uuid.uuid4().hex[:12]}"
        meta = metadata or {}
        meta.update(
            {
                "user_id": str(user_id),
                "category": category,
                "timestamp": datetime.now().isoformat(),
            }
        )

        with self._buffer_lock:
            self._memory_buffer.append((memory_id, content, meta))
            buffer_count = len(self._memory_buffer)
            time_since_flush = time.time() - self._last_flush_time

            if (
                buffer_count >= self._buffer_size
                or time_since_flush > self._flush_interval
            ):
                self._flush_buffer()

        logger.debug("记忆入缓冲: %s (缓冲=%d)", memory_id, buffer_count)
        return memory_id

    def _flush_buffer(self):
        """批量写入缓冲区到 ChromaDB"""
        if not self._memory_buffer or not self._collection:
            return

        items = list(self._memory_buffer)
        try:
            ids = [item[0] for item in items]
            docs = [item[1] for item in items]
            metas = [item[2] for item in items]
            self._collection.add(ids=ids, documents=docs, metadatas=metas)
            logger.info("ChromaDB 批量写入 %d 条记忆", len(items))
        except Exception as e:
            logger.warning("批量写入失败 (%s)，重建后重试...", e)
            self._rebuild_collection()
            try:
                ids = [item[0] for item in items]
                docs = [item[1] for item in items]
                metas = [item[2] for item in items]
                self._collection.add(ids=ids, documents=docs, metadatas=metas)
                logger.info("重建后批量写入成功: %d 条", len(items))
            except Exception as e2:
                logger.error("重建后写入仍然失败: %s", e2)
        finally:
            self._memory_buffer.clear()
            self._last_flush_time = time.time()

    # ── 检索 ─────────────────────────────────────────────────────────────────
    def search_memories(
        self, query: str, user_id=None, top_k: int = 5
    ) -> List[Dict[str, Any]]:
        """向量检索记忆（带 distance）

        Args:
            query:   查询文本
            user_id: 按用户过滤（None=不过滤）
            top_k:   最大返回条数

        Returns:
            [{"id", "content", "metadata", "distance"}, ...]
        """
        if not self._collection or not query or not query.strip():
            return []

        # 搜索前自动刷入缓冲区
        self._flush_buffer()

        where_filter: Dict[str, Any] = {}
        if user_id is not None:
            where_filter["user_id"] = str(user_id)

        try:
            results = self._collection.query(
                query_texts=[query],
                n_results=top_k,
                where=where_filter if where_filter else None,
            )

            memories: List[Dict[str, Any]] = []
            if results and results.get("ids"):
                ids0 = results["ids"][0]
                if not isinstance(ids0, list):
                    ids0 = [ids0] if ids0 is not None else []
                docs0 = results.get("documents", [[]])[0]
                if not isinstance(docs0, list):
                    docs0 = [docs0] if docs0 is not None else []
                metas0 = results.get("metadatas", [[]])[0]
                if not isinstance(metas0, list):
                    metas0 = [metas0] if metas0 is not None else []
                dists0 = results.get("distances", [[]])[0]
                if not isinstance(dists0, list):
                    dists0 = [dists0] if dists0 is not None else []
                for mem_id, doc, meta, dist in zip(ids0, docs0, metas0, dists0):
                    memories.append({"id": mem_id, "content": doc, "metadata": meta, "distance": dist})

            logger.debug(
                "向量检索: query=%s, user_id=%s, 命中=%d",
                query[:30],
                user_id,
                len(memories),
            )
            return memories
        except Exception as e:
            logger.warning("向量检索失败 (%s)，尝试重建 collection...", e)
            self._rebuild_collection()
            try:
                results = self._collection.query(
                    query_texts=[query],
                    n_results=top_k,
                    where=where_filter if where_filter else None,
                )
                memories: List[Dict[str, Any]] = []
                if results and results.get("ids"):
                    ids0 = results["ids"][0]
                    if not isinstance(ids0, list):
                        ids0 = [ids0] if ids0 is not None else []
                    docs0 = results.get("documents", [[]])[0]
                    if not isinstance(docs0, list):
                        docs0 = [docs0] if docs0 is not None else []
                    metas0 = results.get("metadatas", [[]])[0]
                    if not isinstance(metas0, list):
                        metas0 = [metas0] if metas0 is not None else []
                    dists0 = results.get("distances", [[]])[0]
                    if not isinstance(dists0, list):
                        dists0 = [dists0] if dists0 is not None else []
                    for mem_id, doc, meta, dist in zip(ids0, docs0, metas0, dists0):
                        memories.append({"id": mem_id, "content": doc, "metadata": meta, "distance": dist})
                logger.info("重建后检索成功，命中=%d", len(memories))
                return memories
            except Exception as e2:
                logger.error("重建后检索仍然失败: %s", e2)
                return []

    def flush(self):
        """强制刷入缓冲区（测试用）"""
        self._flush_buffer()

    # ── 重建 ──────────────────────────────────────────────────────────────────
    def _rebuild_collection(self):
        """删除旧 collection 并用当前 embedding function 重建"""
        try:
            self._client.delete_collection("long_term_memory")
        except Exception:
            pass
        embed_fn = get_bge_embedding_function()
        self._collection = self._client.get_or_create_collection(
            name="long_term_memory",
            embedding_function=embed_fn,
        )
        self._embedding_ready = True
        self._collection_ready_event.set()
        logger.info("ChromaDB collection 已重建")

    # ── 删除 / 统计 / 清空 ────────────────────────────────────────────────────
    def update_metadata(self, memory_id: str, metadata: Dict[str, Any]) -> bool:
        """更新单条记忆的元数据

        Args:
            memory_id: 记忆 ID
            metadata:  要合并的新元数据

        Returns:
            是否成功
        """
        if not self._collection:
            return False
        try:
            existing = self._collection.get(ids=[memory_id], include=["metadatas"])
            if not existing or not existing["ids"]:
                logger.warning("记忆不存在: %s", memory_id)
                return False
            old_meta = existing["metadatas"][0] or {}
            old_meta.update(metadata)
            self._collection.update(ids=[memory_id], metadatas=[old_meta])
            return True
        except Exception as e:
            logger.error("更新记忆元数据失败: %s", e)
            return False

    def delete_memory(self, memory_id: str):
        """删除单条记忆"""
        if not self._collection:
            return
        try:
            self._collection.delete(ids=[memory_id])
            logger.info("记忆已删除: %s", memory_id)
        except Exception as e:
            logger.error("删除记忆失败: %s", e)

    # ── 阶段 4 单源账本: 级联删 + 幽灵回查 ─────────────────────────────────
    # 账本(user_profile/agent_notes)是唯一事实来源; 向量只是索引。
    # 账本删条时登记 fact_id, vector_memory 在 flush 时级联删对应向量,
    # 治"账本瘦身后向量还在"的幽灵。

    def register_cascade_deletes(self, fact_ids: List[str]):
        """账本删条时登记, flush / 就绪 / atexit 时级联删对应向量副本"""
        if not fact_ids:
            return
        _ensure_cascade_globals()
        assert _cascade_lock is not None and _pending_cascade_deletes is not None
        with _cascade_lock:
            for fid in fact_ids:
                _pending_cascade_deletes.add(fid)

    def _drain_pending_deletes(self):
        """消费挂起的级联删清单(集合就绪 / atexit 时调用, 治幽灵向量)"""
        _ensure_cascade_globals()
        assert _cascade_lock is not None and _pending_cascade_deletes is not None
        if not _pending_cascade_deletes:
            return
        with _cascade_lock:
            to_delete = list(_pending_cascade_deletes)
            _pending_cascade_deletes.clear()
        if not self._collection:
            # 集合没就绪, 退回清单等下次(不丢)
            with _cascade_lock:
                _pending_cascade_deletes.update(to_delete)
            return
        for fid in to_delete:
            try:
                self._collection.delete(ids=[fid])
            except Exception:
                # Chroma 删不存在的 id 会抛, 忽略
                pass

    def count(self) -> int:
        """返回集合中的记忆总数"""
        if not self._collection:
            return 0
        try:
            return self._collection.count()
        except Exception:
            return 0

    def clear_all(self):
        """清空所有记忆（重建集合）"""
        old_collection = self._collection
        if not old_collection:
            return
        self._collection = None  # 先置空，避免中间状态不一致
        try:
            self._client.delete_collection("long_term_memory")
            embed_fn = get_bge_embedding_function()
            self._collection = self._client.get_or_create_collection(
                name="long_term_memory",
                embedding_function=embed_fn,
            )
            logger.info("向量库已清空并重建")
        except Exception as e:
            logger.error("清空向量库失败: %s", e)
            self._collection = old_collection  # 恢复旧引用

    def cleanup_old_memories(self, keep_last: int = 1000):
        """清理旧记忆，保留最近 keep_last 条

        ChromaDB 不支持按时间删除，这里采用 get → delete 策略：
        先获取全部ID，按时间排序后删除多余部分。
        """
        if not self._collection:
            return 0

        try:
            all_data = self._collection.get(include=["metadatas"])
            total = len(all_data["ids"])
            if total <= keep_last:
                logger.info("记忆总数 %d <= keep_last %d, 无需清理", total, keep_last)
                return 0

            # 按 timestamp 排序（取最新 keep_last 条）
            items = list(zip(all_data["ids"], all_data["metadatas"]))
            items.sort(
                key=lambda x: x[1].get("timestamp", "0000") if x[1] else "0000",
                reverse=True,
            )

            to_delete = [item[0] for item in items[keep_last:]]
            if to_delete:
                self._collection.delete(ids=to_delete)
                logger.info(
                    "清理旧记忆: 删除 %d 条, 保留 %d 条", len(to_delete), keep_last
                )

            return len(to_delete)
        except Exception as e:
            logger.error("清理旧记忆失败: %s", e)
            return 0

    def backup_memory(self, backup_dir: str = None) -> bool:
        """备份向量存储

        Args:
            backup_dir: 备份目录，默认为 persist_dir/backups

        Returns:
            是否备份成功
        """
        try:
            import datetime
            import shutil

            if backup_dir is None:
                backup_dir = os.path.join(self.persist_dir, "backups")
            os.makedirs(backup_dir, exist_ok=True)

            # 创建带时间戳的备份目录
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = os.path.join(backup_dir, f"backup_{timestamp}")

            # 检查备份目录是否已存在（避免重复备份）
            if os.path.exists(backup_path):
                logger.warning("备份目录已存在，跳过: %s", backup_path)
                return True

            # 只复制chromadb数据文件，不复制backups目录
            chroma_files = [
                f
                for f in os.listdir(self.persist_dir)
                if not f.startswith(".") and f != "backups"
            ]

            if chroma_files:
                os.makedirs(backup_path, exist_ok=True)
                for item in chroma_files:
                    src = os.path.join(self.persist_dir, item)
                    dst = os.path.join(backup_path, item)
                    if os.path.isdir(src):
                        shutil.copytree(src, dst)
                    else:
                        shutil.copy2(src, dst)

                logger.info(
                    "向量存储备份成功: %s (共%d个文件)", backup_path, len(chroma_files)
                )
                return True
            else:
                logger.warning("没有可备份的文件")
                return False
        except Exception as e:
            logger.error("备份向量存储失败: %s", e)
            return False

    def restore_memory(self, backup_path: str) -> bool:
        """从备份恢复向量存储

        Args:
            backup_path: 备份路径

        Returns:
            是否恢复成功
        """
        try:
            import shutil

            if not os.path.exists(backup_path):
                logger.error("备份路径不存在: %s", backup_path)
                return False

            # 停止当前连接
            if self._collection:
                # 这里可以添加关闭连接的逻辑
                pass

            # 备份当前数据（以防万一）
            self.backup_memory()

            # 清空当前目录并复制备份
            shutil.rmtree(self.persist_dir)
            shutil.copytree(backup_path, self.persist_dir)

            # 重新初始化
            self._ensure_collection()
            logger.info("向量存储从备份恢复成功: %s", backup_path)
            return True
        except Exception as e:
            logger.error("恢复向量存储失败: %s", e)
            return False

    def get_memory_stats(self) -> Dict[str, Any]:
        """获取内存统计信息

        Returns:
            统计信息
        """
        stats = {
            "total_memories": self.count(),
            "persist_dir": self.persist_dir,
            "buffer_size": len(self._memory_buffer),
            "last_flush_time": self._last_flush_time,
            "buffer_flush_interval": self._flush_interval,
            "buffer_max_size": self._buffer_size,
        }

        # 分类统计
        try:
            if self._collection:
                all_data = self._collection.get(include=["metadatas"])
                categories = {}
                for meta in all_data.get("metadatas", []):
                    if meta:
                        category = meta.get("category", "general")
                        categories[category] = categories.get(category, 0) + 1
                stats["category_distribution"] = categories
        except Exception as e:
            logger.error("获取分类统计失败: %s", e)

        return stats

    def optimize_memory(self):
        """优化内存存储

        执行清理和压缩操作
        """
        try:
            # 清理旧记忆
            deleted = self.cleanup_old_memories()

            # 执行备份
            self.backup_memory()

            logger.info("内存优化完成，删除了 %d 条旧记忆", deleted)
            return {"deleted_count": deleted, "success": True}
        except Exception as e:
            logger.error("内存优化失败: %s", e)
            return {"success": False, "error": str(e)}

    def get_embedding_dimension(self) -> int:
        """获取 embedding 向量维度

        Returns:
            embedding 维度
        """
        try:
            embed_fn = get_bge_embedding_function()

            if hasattr(embed_fn, "get_dimension"):
                return embed_fn.get_dimension()

            if hasattr(embed_fn, "_load_model"):
                embed_fn._load_model()
                return embed_fn._model.get_sentence_embedding_dimension()

            return 768
        except Exception as e:
            logger.error("获取 embedding 维度失败: %s", e)
            return 0

    def test_embedding(self) -> Dict[str, Any]:
        """测试 embedding 是否正常工作

        Returns:
            测试结果字典
        """
        try:
            embed_fn = get_bge_embedding_function()

            test_texts = [
                "深度学习是机器学习的一个分支",
                "人工智能改变了我们的生活方式",
                "Python是一门强大的编程语言",
            ]

            embeddings = embed_fn(test_texts)

            model_name = getattr(embed_fn, "model_name", "Local 哈希")
            device = getattr(embed_fn, "device", "local")

            return {
                "success": True,
                "model": model_name,
                "dimension": len(embeddings[0]) if embeddings else 0,
                "device": device,
                "test_count": len(test_texts),
                "sample_norm": (
                    round(
                        sum(sum(e * e for e in emb) ** 0.5 for emb in embeddings)
                        / len(embeddings),
                        4,
                    )
                    if embeddings
                    else 0
                ),
            }
        except Exception as e:
            logger.error("Embedding 测试失败: %s", e)
            return {"success": False, "error": str(e)}
