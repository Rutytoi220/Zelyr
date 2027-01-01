"""Fast (<10 ms CPU) pure-NumPy task-profile classifier for SmartRouter.

Predicts task ``domain`` (``casual``, ``file_lookup``, ``sysadmin``, ``coding``,
``reasoning``, ``vision``) and ``complexity`` (``0.0–1.0``) without predicting
or hardcoding any model names.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from zelyr.engine.models_registry import VALID_DOMAINS

DOMAINS: tuple[str, ...] = VALID_DOMAINS
DOMAIN_TO_IDX: Dict[str, int] = {d: i for i, d in enumerate(DOMAINS)}

DEFAULT_DIM = 1024
_TOKEN_RE = re.compile(r"[a-z0-9_./:-]+", re.IGNORECASE)
_FILE_EXT_RE = re.compile(r"\.[a-z0-9]{1,6}\b", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:^|\s)(?:/|\./|~/)[a-z0-9_./-]+", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```|`[^`]+`")
_IMAGE_RE = re.compile(
    r"\b(?:image|img|png|jpg|jpeg|webp|screenshot|screnshot|screen|capture|photo|diagram|diagramme|chart|layout|ui|clipped|overlap|overlapping|visual|pixel|camera|ecran|écran|capture d'ecran)\b",
    re.IGNORECASE,
)
_SYS_RE = re.compile(
    r"\b(?:systemd|systemctl|journalctl|cron|docker|nginx|ngnix|ssh|firewall|ufw|iptables|disk|ram|cpu|gpu|vram|memory|process|kill|port|dns|network|kernel|mount|chmod|chown|sudo|apt|pacman|pip|ollama|redemarre|redémarre)\b",
    re.IGNORECASE,
)
_CODE_RE = re.compile(
    r"\b(?:python|pyhton|rust|typescript|javascript|sql|bash|function|fonction|class|refactor|debug|pytest|unit test|tests unitaires|bug|traceback|exception|compile|build|git|diff|pr|commit|api|endpoint|async|regex|algorithm|corrige|ecris|écris)\b",
    re.IGNORECASE,
)
_FILE_RE = re.compile(
    r"\b(?:read|lis|open|ouvre|find|locate|search|grep|exists|existe|path|folder|dossier|directory|file|files|fichier|fichiers|list|ls|cat|head|tail|line|lines|toml|yaml|json|markdown|readme|config|dockerfile)\b",
    re.IGNORECASE,
)
_REASON_RE = re.compile(
    r"\b(?:prove|prouve|proof|derive|trade[- ]?off|tradeoffs|architecture|design|compare|analyze|analyse|explain why|explique pourquoi|step[- ]by[- ]step|hypothesis|theorem|optimize|complexity|complexite|big[- ]o|plan|strategy|evaluate)\b",
    re.IGNORECASE,
)
_NUM_STRUCT_FEATS = 12


@dataclass(frozen=True)
class TaskProfilePrediction:
    """Predicted domain and complexity for a user prompt."""

    domain: str
    complexity: float
    confidence: float
    probabilities: Dict[str, float]
    latency_ms: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "domain": self.domain,
            "complexity": round(self.complexity, 4),
            "confidence": round(self.confidence, 4),
            "probabilities": {k: round(v, 4) for k, v in self.probabilities.items()},
            "latency_ms": round(self.latency_ms, 3),
        }


def _hash_feature(key: str, dim: int) -> Tuple[int, float]:
    h = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(h, "little", signed=False)
    idx = val % dim
    sign = 1.0 if ((val >> 63) & 1) == 0 else -1.0
    return idx, sign


def featurize_prompt(prompt: str, *, dim: int = DEFAULT_DIM) -> np.ndarray:
    """Extract a deterministic L2-normalized sparse-hashed feature vector for ``prompt``."""
    text = str(prompt or "").strip()
    low = text.lower()
    vec = np.zeros(dim + _NUM_STRUCT_FEATS, dtype=np.float32)

    tokens = _TOKEN_RE.findall(low)
    for tok in tokens:
        idx, sign = _hash_feature(f"w:{tok}", dim)
        vec[idx] += sign
        # Also hash extension suffix if token looks like a filename.
        if "." in tok and not tok.startswith("."):
            ext = tok.rsplit(".", 1)[-1]
            if 1 <= len(ext) <= 6:
                e_idx, e_sign = _hash_feature(f"ext:{ext}", dim)
                vec[e_idx] += e_sign * 1.2
    for i in range(len(tokens) - 1):
        idx, sign = _hash_feature(f"b:{tokens[i]}_{tokens[i + 1]}", dim)
        vec[idx] += sign * 0.7
    # Lightweight character 4-grams for typo and EN/FR morphology resilience.
    for tok in tokens:
        if len(tok) >= 4:
            padded = f"<{tok}>"
            for i in range(len(padded) - 3):
                c_idx, c_sign = _hash_feature(f"c:{padded[i : i + 4]}", dim)
                vec[c_idx] += c_sign * 0.25

    # Normalize hashed lexical slice before appending structural signals.
    norm = float(np.linalg.norm(vec[:dim]))
    if norm > 0.0:
        vec[:dim] /= norm

    # Structural cues (indices dim .. dim + 11).
    length_scaled = min(1.0, len(text) / 300.0)
    tok_scaled = min(1.0, len(tokens) / 50.0)
    clause_count = min(1.0, (text.count(",") + text.count(";") + text.count(" and ") + text.count(" then ")) / 6.0)
    q_depth = min(1.0, text.count("?") / 3.0)
    has_ext = 1.0 if _FILE_EXT_RE.search(low) else 0.0
    has_path = 1.0 if _PATH_RE.search(low) else 0.0
    has_code = 1.0 if _CODE_FENCE_RE.search(text) else 0.0
    hit_vis = min(1.0, len(_IMAGE_RE.findall(low)) / 2.0)
    hit_sys = min(1.0, len(_SYS_RE.findall(low)) / 2.0)
    hit_code = min(1.0, len(_CODE_RE.findall(low)) / 2.0)
    hit_file = min(1.0, len(_FILE_RE.findall(low)) / 2.0)
    hit_reason = min(1.0, len(_REASON_RE.findall(low)) / 2.0)

    vec[dim:] = np.array(
        [
            length_scaled,
            tok_scaled,
            clause_count,
            q_depth,
            has_ext,
            has_path,
            has_code,
            hit_vis,
            hit_sys,
            hit_code,
            hit_file,
            hit_reason,
        ],
        dtype=np.float32,
    )
    return vec


def _softmax(logits: np.ndarray) -> np.ndarray:
    shifted = logits - np.max(logits, axis=-1, keepdims=True)
    exp = np.exp(shifted)
    return exp / np.sum(exp, axis=-1, keepdims=True)


def default_model_artifact_path() -> Path:
    return Path(__file__).resolve().parents[1] / "eval" / "smart_router_classifier.npz"


class TaskProfileClassifier:
    """Pure-NumPy multinomial logistic + ridge classifier for ``(domain, complexity)``."""

    def __init__(
        self,
        *,
        dim: int = DEFAULT_DIM,
        W_cls: Optional[np.ndarray] = None,
        b_cls: Optional[np.ndarray] = None,
        w_reg: Optional[np.ndarray] = None,
        b_reg: float = 0.35,
    ) -> None:
        self.dim = dim
        n_feat = dim + _NUM_STRUCT_FEATS
        n_cls = len(DOMAINS)
        self.W_cls = W_cls if W_cls is not None else np.zeros((n_feat, n_cls), dtype=np.float32)
        self.b_cls = b_cls if b_cls is not None else np.zeros((n_cls,), dtype=np.float32)
        self.w_reg = w_reg if w_reg is not None else np.zeros((n_feat,), dtype=np.float32)
        self.b_reg = float(b_reg)

    def fit(
        self,
        prompts: Sequence[str],
        domains: Sequence[str],
        complexities: Sequence[float],
        *,
        epochs: int = 250,
        lr: float = 0.6,
        l2_cls: float = 1e-2,
        l2_reg: float = 1.0,
    ) -> "TaskProfileClassifier":
        """Train domain softmax classifier and complexity ridge regressor."""
        n = len(prompts)
        if n == 0:
            raise ValueError("Cannot train TaskProfileClassifier on empty dataset")

        X = np.stack([featurize_prompt(p, dim=self.dim) for p in prompts], axis=0)
        y_cls = np.array([DOMAIN_TO_IDX[d] for d in domains], dtype=np.int64)
        y_one = np.eye(len(DOMAINS), dtype=np.float32)[y_cls]
        y_reg = np.clip(np.array(complexities, dtype=np.float32), 0.0, 1.0)

        # Multinomial logistic regression via batch gradient descent.
        W = np.zeros((X.shape[1], len(DOMAINS)), dtype=np.float32)
        b = np.zeros((len(DOMAINS),), dtype=np.float32)
        for _ in range(epochs):
            probs = _softmax(X @ W + b)
            diff = (probs - y_one) / float(n)
            grad_W = X.T @ diff + l2_cls * W
            grad_b = np.sum(diff, axis=0)
            W -= lr * grad_W
            b -= lr * grad_b
        self.W_cls = W.astype(np.float32)
        self.b_cls = b.astype(np.float32)

        # Closed-form Ridge regression for complexity.
        y_mean = float(np.mean(y_reg))
        X_mean = np.mean(X, axis=0)
        Xc = X - X_mean
        yc = y_reg - y_mean
        reg_mat = Xc.T @ Xc + l2_reg * np.eye(X.shape[1], dtype=np.float32)
        w_r = np.linalg.solve(reg_mat, Xc.T @ yc).astype(np.float32)
        self.w_reg = w_r
        self.b_reg = float(y_mean - float(X_mean @ w_r))
        return self

    def predict(self, prompt: str) -> TaskProfilePrediction:
        """Predict ``(domain, complexity)`` for a single prompt."""
        t0 = time.perf_counter()
        x = featurize_prompt(prompt, dim=self.dim)
        probs = _softmax(x @ self.W_cls + self.b_cls)
        idx = int(np.argmax(probs))
        domain = DOMAINS[idx]
        confidence = float(probs[idx])
        comp = float(np.clip(float(x @ self.w_reg + self.b_reg), 0.0, 1.0))
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return TaskProfilePrediction(
            domain=domain,
            complexity=comp,
            confidence=confidence,
            probabilities={d: float(probs[i]) for i, d in enumerate(DOMAINS)},
            latency_ms=dt_ms,
        )

    def save(self, path: Optional[Path] = None) -> Path:
        target = path or default_model_artifact_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(
            target,
            dim=np.array([self.dim], dtype=np.int32),
            W_cls=self.W_cls,
            b_cls=self.b_cls,
            w_reg=self.w_reg,
            b_reg=np.array([self.b_reg], dtype=np.float32),
        )
        return target

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "TaskProfileClassifier":
        target = path or default_model_artifact_path()
        data = np.load(target)
        return cls(
            dim=int(data["dim"][0]),
            W_cls=data["W_cls"].astype(np.float32),
            b_cls=data["b_cls"].astype(np.float32),
            w_reg=data["w_reg"].astype(np.float32),
            b_reg=float(data["b_reg"][0]),
        )


def load_labeled_split(path: Path) -> List[Dict[str, Any]]:
    """Load a JSONL dataset with ``prompt``, ``domain``, and ``complexity`` fields."""
    rows: List[Dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        item = json.loads(line)
        if item.get("domain") not in DOMAIN_TO_IDX:
            raise ValueError(f"Unknown domain {item.get('domain')!r} in {path}")
        rows.append(item)
    return rows


_CACHED_CLASSIFIER: Optional[TaskProfileClassifier] = None


def load_default_classifier() -> Optional[TaskProfileClassifier]:
    """Load and cache the trained default classifier artifact if present."""
    global _CACHED_CLASSIFIER
    if _CACHED_CLASSIFIER is not None:
        return _CACHED_CLASSIFIER
    path = default_model_artifact_path()
    if not path.is_file():
        return None
    try:
        _CACHED_CLASSIFIER = TaskProfileClassifier.load(path)
        return _CACHED_CLASSIFIER
    except Exception:
        return None
