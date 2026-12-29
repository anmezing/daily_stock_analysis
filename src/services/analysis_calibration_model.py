# -*- coding: utf-8 -*-
"""Trainable calibration model for analysis feedback loops.

Default strategy:
1. Prefer a tree-based classifier (HistGradientBoostingClassifier) when
   scikit-learn is available.
2. Support LogisticRegression only when explicitly selected.
3. Train a global model plus per-market submodels when enough samples exist.
4. Fall back to the previous Gaussian Naive Bayes implementation only when the
   sklearn backend is unavailable or the scoped sample set is too small.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import pickle
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


def _label_end_date(sample: Dict[str, Any]) -> date:
    """Day on whose close the sample's label became known.

    Uses the backtest's real last window bar when recorded (a stock missing
    bars ends later than the calendar estimate); otherwise estimates with
    market sessions plus one session for post-close signals. The later of
    the two is used so a missing-bar label can never end before the estimate.
    """
    signal_day = datetime.strptime(str(sample.get("analysis_date"))[:10], "%Y-%m-%d").date()
    estimated = _add_trading_sessions(
        signal_day,
        (int(sample.get("window_days") or 0) or 10) + 1,
        str(sample.get("market") or "us"),
    )
    recorded = sample.get("label_end_date")
    if recorded:
        actual = datetime.strptime(str(recorded)[:10], "%Y-%m-%d").date()
        return max(actual, estimated)
    return estimated


def _add_trading_sessions(day: date, sessions: int, market: str) -> date:
    """Date of the ``sessions``-th trading day after ``day`` (weekday fallback without a calendar)."""
    try:
        from src.core.trading_calendar import is_market_open
    except Exception:  # pragma: no cover - defensive
        is_market_open = None  # type: ignore[assignment]
    cursor = day
    counted = 0
    for _ in range(max(1, sessions) * 3 + 30):
        if counted >= sessions:
            break
        cursor += timedelta(days=1)
        if cursor.weekday() >= 5:
            continue
        try:
            open_day = True if is_market_open is None else bool(is_market_open(market, cursor))
        except Exception:
            open_day = True
        if open_day:
            counted += 1
    return cursor

logger = logging.getLogger(__name__)

_MODEL_VERSION = 2
_VARIANCE_FLOOR = 1e-4
_TREE_BACKEND = "hist_gradient_boosting"
_LOGISTIC_BACKEND = "logistic_regression"
_NB_BACKEND = "naive_bayes"
_DEFAULT_SCOPE = "global"

try:
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression

    _SKLEARN_AVAILABLE = True
except Exception:  # pragma: no cover - exercised only when sklearn missing
    HistGradientBoostingClassifier = None
    LogisticRegression = None
    _SKLEARN_AVAILABLE = False


@dataclass
class SmallCalibrationPrediction:
    """Prediction payload returned by the calibration model."""

    predicted_signal: str
    confidence: float
    probabilities: Dict[str, float]
    sample_count: int
    validation_accuracy: Optional[float] = None
    validation_count: int = 0
    baseline_accuracy: Optional[float] = None
    engine: str = _NB_BACKEND
    scope: str = _DEFAULT_SCOPE
    validation_metrics: Optional[Dict[str, Any]] = None
    # 同一验证集上"不校准、直接用原始信号"的准确率：模型必须同时跑赢它和多数类基准
    raw_signal_accuracy: Optional[float] = None


    def to_dict(self) -> Dict[str, Any]:
        payload = {
            "predicted_signal": self.predicted_signal,
            "confidence": self.confidence,
            "probabilities": dict(self.probabilities),
            "sample_count": self.sample_count,
            "validation_accuracy": self.validation_accuracy,
            "validation_count": self.validation_count,
            "baseline_accuracy": self.baseline_accuracy,
            "raw_signal_accuracy": self.raw_signal_accuracy,
            "engine": self.engine,
            "scope": self.scope,
        }
        if self.validation_metrics is not None:
            payload["validation_metrics"] = dict(self.validation_metrics)
        return payload


class SmallCalibrationModel:
    """Tree-first trainable calibration model with JSON persistence."""

    def __init__(
        self,
        *,
        feature_names: Sequence[str],
        submodels: Dict[str, Dict[str, Any]],
        sample_count: int,
        trained_at_ts: Optional[float] = None,
        preferred_backend: str = _TREE_BACKEND,
    ) -> None:
        self.feature_names = list(feature_names)
        self.submodels = submodels
        self.sample_count = int(sample_count)
        self.trained_at_ts = float(trained_at_ts or time.time())
        self.preferred_backend = preferred_backend
        # 训练样本的口径：回测引擎修订与标签期限。口径变化后旧模型不能继续参与预测。
        self.provenance: Dict[str, Any] = {}
        self._runtime_cache: Dict[str, Any] = {}

    @property
    def labels(self) -> List[str]:
        global_model = self.submodels.get(_DEFAULT_SCOPE) or next(iter(self.submodels.values()), {})
        return list(global_model.get("label_names") or [])

    @property
    def validation_accuracy(self) -> Optional[float]:
        global_model = self.submodels.get(_DEFAULT_SCOPE) or {}
        return global_model.get("validation_accuracy")

    @property
    def validation_count(self) -> int:
        global_model = self.submodels.get(_DEFAULT_SCOPE) or {}
        return int(global_model.get("validation_count") or 0)

    @property
    def baseline_accuracy(self) -> Optional[float]:
        global_model = self.submodels.get(_DEFAULT_SCOPE) or {}
        return global_model.get("baseline_accuracy")

    @property
    def raw_signal_accuracy(self) -> Optional[float]:
        global_model = self.submodels.get(_DEFAULT_SCOPE) or {}
        return global_model.get("raw_signal_accuracy")

    @property
    def validation_metrics(self) -> Optional[Dict[str, Any]]:
        global_model = self.submodels.get(_DEFAULT_SCOPE) or {}
        metrics = global_model.get("validation_metrics")
        return dict(metrics) if isinstance(metrics, dict) else None

    @property
    def label_distribution(self) -> Dict[str, Any]:
        global_model = self.submodels.get(_DEFAULT_SCOPE) or {}
        distribution = global_model.get("label_distribution") or {}
        return dict(distribution) if isinstance(distribution, dict) else {}

    @staticmethod
    def backend_capabilities() -> Dict[str, Any]:
        return {
            "tree_backend": _TREE_BACKEND,
            "logistic_backend": _LOGISTIC_BACKEND,
            "naive_bayes_backend": _NB_BACKEND,
            "sklearn_available": _SKLEARN_AVAILABLE,
        }


    @classmethod
    def fit(
        cls,
        samples: Sequence[Dict[str, Any]],
        *,
        preferred_backend: str = "tree",
        market_split: bool = True,
        min_scope_samples: int = 18,
    ) -> Optional["SmallCalibrationModel"]:
        ordered_samples = [sample for sample in samples if isinstance(sample, dict)]
        if len(ordered_samples) < 6:
            return None

        feature_names = sorted(
            {
                str(name)
                for sample in ordered_samples
                for name in (sample.get("features") or {}).keys()
            }
        )
        if not feature_names:
            return None

        scope_samples: Dict[str, List[Dict[str, Any]]] = {_DEFAULT_SCOPE: list(ordered_samples)}
        if market_split:
            for market in ("cn", "hk", "us"):
                scoped_rows = [
                    sample
                    for sample in ordered_samples
                    if str(sample.get("market") or "").strip().lower() == market
                ]
                if len(scoped_rows) >= min_scope_samples:
                    scope_samples[market] = scoped_rows

        submodels: Dict[str, Dict[str, Any]] = {}
        for scope, scoped_rows in scope_samples.items():
            trained = cls._fit_scope_model(
                scoped_rows,
                feature_names,
                preferred_backend=preferred_backend,
            )
            if trained is not None:
                trained["scope"] = scope
                submodels[scope] = trained

        if _DEFAULT_SCOPE not in submodels:
            return None

        actual_backend = str(
            (submodels.get(_DEFAULT_SCOPE) or {}).get("engine")
            or preferred_backend
        )
        return cls(
            feature_names=feature_names,
            submodels=submodels,
            sample_count=len(ordered_samples),
            preferred_backend=actual_backend,
        )

    @staticmethod
    def _split_by_date(
        samples: Sequence[Dict[str, Any]],
        *,
        train_ratio: float = 0.7,
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """按信号日切分训练/验证集，并在中间留出隔离期。

        标签是 N 日前向收益，相邻信号日的窗口高度重叠。若按样本序号切分，
        验证集会与训练集共享同一段行情，准确率必然虚高。这里改为：
        训练集 = 截止到某日；验证集 = 该日 + 窗口长度之后，中间整段丢弃。
        """
        dated = [
            (str(sample.get("analysis_date") or ""), sample) for sample in samples
        ]
        dates = sorted({day for day, _ in dated if day})
        if len(dates) < 3:
            return [], []

        split_at = max(1, int(len(dates) * train_ratio))
        split_at = min(split_at, len(dates))
        split_day = dates[split_at - 1]

        train = [sample for day, sample in dated if day and day <= split_day]
        # 隔离期按"训练标签实际结束的交易日"计算：N 日标签覆盖信号日之后的 N 个交易日
        # （盘后信号从 T+1 起算，因此多留 1 个交易日）。按自然日加 N 天在周末/节假日/停牌时
        # 会让最后一批训练标签与验证集共享行情。
        try:
            label_ends = [_label_end_date(sample) for sample in train]
        except (TypeError, ValueError):
            return [], []
        if not label_ends:
            return [], []
        cutoff_str = max(label_ends).isoformat()

        validation = [sample for day, sample in dated if day and day > cutoff_str]
        return train, validation

    @classmethod
    def _fit_scope_model(
        cls,
        samples: Sequence[Dict[str, Any]],
        feature_names: Sequence[str],
        *,
        preferred_backend: str,
    ) -> Optional[Dict[str, Any]]:
        if len(samples) < 6:
            return None

        ordered = list(samples)
        train_samples, validation_samples = cls._split_by_date(ordered)
        # 没有干净的验证集就不出模型：宁可不用，也不要给一个无法验证准确度的模型
        if len(train_samples) < 10 or len(validation_samples) < 5:
            return None

        labels = sorted(
            {
                str(sample.get("label") or "").strip().lower()
                for sample in train_samples
                if str(sample.get("label") or "").strip()
            }
        )
        if len(labels) < 2:
            # 训练集单一类别，没有可学的判别边界
            return None

        backend = cls._resolve_backend(
            preferred_backend=preferred_backend,
            sample_count=len(samples),
        )

        trained: Optional[Dict[str, Any]] = None
        if backend == _TREE_BACKEND:
            trained = cls._fit_tree_backend(train_samples, validation_samples, feature_names, labels)
        elif backend == _LOGISTIC_BACKEND:
            trained = cls._fit_logistic_backend(train_samples, validation_samples, feature_names, labels)
        if trained is None:
            trained = cls._fit_nb_backend(train_samples, validation_samples, feature_names, labels)
        if trained is not None:
            trained["raw_signal_accuracy"] = cls._compute_raw_signal_accuracy(validation_samples)
        return trained

    @staticmethod
    def _compute_raw_signal_accuracy(samples: Sequence[Dict[str, Any]]) -> Optional[float]:
        """Accuracy of the uncalibrated raw signal on the same validation samples."""
        pairs = [
            (str(sample.get("raw_signal") or "").strip().lower(), str(sample.get("label") or "").strip().lower())
            for sample in samples
        ]
        pairs = [(raw, label) for raw, label in pairs if raw and label]
        if not pairs:
            return None
        return sum(1 for raw, label in pairs if raw == label) / len(pairs)

    @staticmethod
    def _resolve_backend(*, preferred_backend: str, sample_count: int) -> str:
        normalized = str(preferred_backend or "tree").strip().lower()
        if normalized in {"naive_bayes", "nb", _NB_BACKEND}:
            return _NB_BACKEND
        if normalized in {"logistic", "logistic_regression", "lr", _LOGISTIC_BACKEND}:
            if _SKLEARN_AVAILABLE and LogisticRegression is not None and sample_count >= 12:
                return _LOGISTIC_BACKEND
            return _NB_BACKEND
        if normalized in {"tree", "auto", _TREE_BACKEND} and _SKLEARN_AVAILABLE and sample_count >= 12:
            return _TREE_BACKEND
        return _NB_BACKEND

    @staticmethod
    def _vectorize_dict(features: Dict[str, Any], feature_names: Sequence[str]) -> Dict[str, float]:
        vector: Dict[str, float] = {}
        for feature_name in feature_names:
            raw_value = features.get(feature_name, 0.0)
            try:
                vector[feature_name] = float(raw_value)
            except (TypeError, ValueError):
                vector[feature_name] = 0.0
        return vector

    @classmethod
    def _vectorize_list(cls, features: Dict[str, Any], feature_names: Sequence[str]) -> List[float]:
        vector = cls._vectorize_dict(features, feature_names)
        return [vector[feature_name] for feature_name in feature_names]

    @classmethod
    def _fit_tree_backend(
        cls,
        train_samples: Sequence[Dict[str, Any]],
        validation_samples: Sequence[Dict[str, Any]],
        feature_names: Sequence[str],
        label_names: Sequence[str],
    ) -> Optional[Dict[str, Any]]:
        if not _SKLEARN_AVAILABLE or HistGradientBoostingClassifier is None:
            return None

        X_train = [cls._vectorize_list(sample.get("features") or {}, feature_names) for sample in train_samples]
        y_train = [str(sample.get("label") or "").strip().lower() for sample in train_samples]
        if len({label for label in y_train if label}) < 2:
            return None

        model = HistGradientBoostingClassifier(
            loss="log_loss",
            learning_rate=0.05,
            max_iter=240,
            max_depth=6,
            min_samples_leaf=max(4, len(train_samples) // 18),
            l2_regularization=0.08,
            random_state=42,
        )
        model.fit(X_train, y_train)

        validation_metrics = cls._evaluate_tree_metrics(
            model,
            validation_samples,
            feature_names,
        )
        validation_accuracy = validation_metrics.get("accuracy") if validation_metrics else None
        baseline_accuracy = cls._compute_baseline_accuracy(validation_samples) if validation_samples else None

        payload = base64.b64encode(pickle.dumps(model, protocol=pickle.HIGHEST_PROTOCOL)).decode("ascii")
        return {
            "engine": _TREE_BACKEND,
            "sample_count": len(train_samples) + len(validation_samples),
            "validation_accuracy": validation_accuracy,
            "validation_count": len(validation_samples),
            "validation_metrics": validation_metrics,
            "baseline_accuracy": baseline_accuracy,
            "label_distribution": cls._compute_label_distribution(train_samples + validation_samples),
            "label_names": list(getattr(model, "classes_", label_names)),
            "artifact_b64": payload,
        }

    @classmethod
    def _fit_logistic_backend(
        cls,
        train_samples: Sequence[Dict[str, Any]],
        validation_samples: Sequence[Dict[str, Any]],
        feature_names: Sequence[str],
        label_names: Sequence[str],
    ) -> Optional[Dict[str, Any]]:
        if not _SKLEARN_AVAILABLE or LogisticRegression is None:
            return None

        X_train = [cls._vectorize_list(sample.get("features") or {}, feature_names) for sample in train_samples]
        y_train = [str(sample.get("label") or "").strip().lower() for sample in train_samples]
        if len({label for label in y_train if label}) < 2:
            return None

        model = LogisticRegression(
            max_iter=600,
            class_weight="balanced",
            solver="lbfgs",
            random_state=42,
        )
        try:
            model.fit(X_train, y_train)
        except Exception as exc:
            logger.warning("[LearningLoop] 逻辑回归校准模型训练失败: %s", exc)
            return None

        validation_metrics = cls._evaluate_sklearn_metrics(
            model,
            validation_samples,
            feature_names,
        )
        validation_accuracy = validation_metrics.get("accuracy") if validation_metrics else None
        baseline_accuracy = cls._compute_baseline_accuracy(validation_samples) if validation_samples else None

        payload = base64.b64encode(pickle.dumps(model, protocol=pickle.HIGHEST_PROTOCOL)).decode("ascii")
        return {
            "engine": _LOGISTIC_BACKEND,
            "sample_count": len(train_samples) + len(validation_samples),
            "validation_accuracy": validation_accuracy,
            "validation_count": len(validation_samples),
            "validation_metrics": validation_metrics,
            "baseline_accuracy": baseline_accuracy,
            "label_distribution": cls._compute_label_distribution(train_samples + validation_samples),
            "label_names": list(getattr(model, "classes_", label_names)),
            "artifact_b64": payload,
        }


    @classmethod
    def _fit_nb_backend(
        cls,
        train_samples: Sequence[Dict[str, Any]],
        validation_samples: Sequence[Dict[str, Any]],
        feature_names: Sequence[str],
        label_names: Sequence[str],
    ) -> Optional[Dict[str, Any]]:
        class_stats = cls._fit_nb_class_stats(train_samples, feature_names)
        if len(class_stats) < 2:
            return None

        temp_model = cls(
            feature_names=feature_names,
            submodels={
                _DEFAULT_SCOPE: {
                    "engine": _NB_BACKEND,
                    "sample_count": len(train_samples) + len(validation_samples),
                    "validation_accuracy": None,
                    "validation_count": len(validation_samples),
                    "baseline_accuracy": cls._compute_baseline_accuracy(validation_samples) if validation_samples else None,
                    "label_names": list(label_names),
                    "class_stats": class_stats,
                }
            },
            sample_count=len(train_samples) + len(validation_samples),
            preferred_backend=_NB_BACKEND,
        )
        validation_metrics = temp_model._evaluate_metrics(validation_samples, scope=_DEFAULT_SCOPE)
        validation_accuracy = validation_metrics.get("accuracy") if validation_metrics else None
        return {
            "engine": _NB_BACKEND,
            "sample_count": len(train_samples) + len(validation_samples),
            "validation_accuracy": validation_accuracy,
            "validation_count": len(validation_samples),
            "validation_metrics": validation_metrics,
            "baseline_accuracy": cls._compute_baseline_accuracy(validation_samples) if validation_samples else None,
            "label_distribution": cls._compute_label_distribution(train_samples + validation_samples),
            "label_names": list(label_names),
            "class_stats": class_stats,
        }

    @classmethod
    def _fit_nb_class_stats(
        cls,
        samples: Sequence[Dict[str, Any]],
        feature_names: Sequence[str],
    ) -> Dict[str, Dict[str, Any]]:
        label_groups: Dict[str, List[Dict[str, float]]] = {}
        for sample in samples:
            label = str(sample.get("label") or "").strip().lower()
            if not label:
                continue
            label_groups.setdefault(label, []).append(
                cls._vectorize_dict(sample.get("features") or {}, feature_names)
            )

        total = sum(len(rows) for rows in label_groups.values())
        if total <= 0:
            return {}

        class_stats: Dict[str, Dict[str, Any]] = {}
        for label, rows in label_groups.items():
            count = len(rows)
            means: Dict[str, float] = {}
            variances: Dict[str, float] = {}
            for feature_name in feature_names:
                values = [float(row.get(feature_name, 0.0)) for row in rows]
                mean = sum(values) / count
                variance = sum((value - mean) ** 2 for value in values) / count
                means[feature_name] = mean
                variances[feature_name] = max(variance, _VARIANCE_FLOOR)
            class_stats[label] = {
                "count": count,
                "prior": count / total,
                "means": means,
                "variances": variances,
            }
        return class_stats

    @staticmethod
    def _compute_baseline_accuracy(samples: Sequence[Dict[str, Any]]) -> Optional[float]:
        label_counts: Dict[str, int] = {}
        for sample in samples:
            label = str(sample.get("label") or "").strip().lower()
            if label:
                label_counts[label] = label_counts.get(label, 0) + 1
        if not label_counts:
            return None
        return max(label_counts.values()) / max(sum(label_counts.values()), 1)

    @classmethod
    def _compute_label_distribution(cls, samples: Sequence[Dict[str, Any]]) -> Dict[str, int]:
        distribution: Dict[str, int] = {}
        for sample in samples:
            label = str(sample.get("label") or "").strip().lower()
            if label:
                distribution[label] = distribution.get(label, 0) + 1
        return distribution

    @classmethod
    def _build_metrics(cls, actual: Sequence[str], predicted: Sequence[str]) -> Optional[Dict[str, Any]]:
        total = min(len(actual), len(predicted))
        if total <= 0:
            return None

        labels = sorted(set(actual) | set(predicted) | {"buy", "hold", "sell"})
        confusion: Dict[str, Dict[str, int]] = {
            label: {candidate: 0 for candidate in labels}
            for label in labels
        }
        correct = 0
        for expected, output in zip(actual, predicted):
            confusion.setdefault(expected, {candidate: 0 for candidate in labels})
            confusion[expected][output] = confusion[expected].get(output, 0) + 1
            if expected == output:
                correct += 1

        per_label: Dict[str, Dict[str, Any]] = {}
        for label in labels:
            true_positive = confusion.get(label, {}).get(label, 0)
            actual_count = sum(confusion.get(label, {}).values())
            predicted_count = sum(row.get(label, 0) for row in confusion.values())
            precision = true_positive / predicted_count if predicted_count else 0.0
            recall = true_positive / actual_count if actual_count else 0.0
            f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
            per_label[label] = {
                "precision": precision,
                "recall": recall,
                "f1": f1,
                "support": actual_count,
            }

        return {
            "accuracy": correct / total,
            "count": total,
            "confusion_matrix": confusion,
            "per_label": per_label,
        }

    @classmethod
    def _evaluate_sklearn_metrics(
        cls,
        model: Any,
        samples: Sequence[Dict[str, Any]],
        feature_names: Sequence[str],
    ) -> Optional[Dict[str, Any]]:
        actual: List[str] = []
        predicted: List[str] = []
        for sample in samples:
            label = str(sample.get("label") or "").strip().lower()
            if not label:
                continue
            vector = [cls._vectorize_list(sample.get("features") or {}, feature_names)]
            actual.append(label)
            predicted.append(str(model.predict(vector)[0]).strip().lower())
        return cls._build_metrics(actual, predicted)

    @classmethod
    def _evaluate_tree_metrics(
        cls,
        model: Any,
        samples: Sequence[Dict[str, Any]],
        feature_names: Sequence[str],
    ) -> Optional[Dict[str, Any]]:
        return cls._evaluate_sklearn_metrics(model, samples, feature_names)

    def _evaluate_metrics(self, samples: Sequence[Dict[str, Any]], *, scope: str = _DEFAULT_SCOPE) -> Optional[Dict[str, Any]]:
        actual: List[str] = []
        predicted: List[str] = []
        for sample in samples:
            label = str(sample.get("label") or "").strip().lower()
            prediction = self.predict(sample.get("features") or {}, scope_hint=scope)
            if not label or prediction is None:
                continue
            actual.append(label)
            predicted.append(prediction.predicted_signal)
        return self._build_metrics(actual, predicted)

    def _evaluate(self, samples: Sequence[Dict[str, Any]], *, scope: str = _DEFAULT_SCOPE) -> Optional[float]:
        metrics = self._evaluate_metrics(samples, scope=scope)
        return metrics.get("accuracy") if metrics else None

    def _resolve_scopes(self, scope_hint: Optional[str]) -> List[str]:
        scopes: List[str] = []
        normalized_scope = str(scope_hint or "").strip().lower()
        if normalized_scope and normalized_scope in self.submodels:
            scopes.append(normalized_scope)
        if _DEFAULT_SCOPE not in scopes and _DEFAULT_SCOPE in self.submodels:
            scopes.append(_DEFAULT_SCOPE)
        for scope in self.submodels:
            if scope not in scopes:
                scopes.append(scope)
        return scopes

    def predict(
        self,
        features: Dict[str, Any],
        *,
        scope_hint: Optional[str] = None,
    ) -> Optional[SmallCalibrationPrediction]:
        for scope in self._resolve_scopes(scope_hint):
            submodel = self.submodels.get(scope)
            if not submodel:
                continue
            prediction = self._predict_with_submodel(features, scope=scope, submodel=submodel)
            if prediction is not None:
                return prediction
        return None

    def _predict_with_submodel(
        self,
        features: Dict[str, Any],
        *,
        scope: str,
        submodel: Dict[str, Any],
    ) -> Optional[SmallCalibrationPrediction]:
        engine = str(submodel.get("engine") or _NB_BACKEND)
        label_names = list(submodel.get("label_names") or [])
        if not label_names:
            return None

        if engine in {_TREE_BACKEND, _LOGISTIC_BACKEND}:
            model = self._load_runtime_sklearn_model(scope, submodel)
            if model is None:
                return None
            vector = [self._vectorize_list(features, self.feature_names)]
            probabilities_list = model.predict_proba(vector)
            if not probabilities_list.size:  # pragma: no cover - defensive
                return None
            probabilities = {
                str(label): float(probabilities_list[0][idx])
                for idx, label in enumerate(getattr(model, "classes_", label_names))
            }
        else:
            class_stats = submodel.get("class_stats") or {}
            probabilities = self._predict_nb_probabilities(features, class_stats)
            if not probabilities:
                return None

        predicted_signal = max(probabilities.items(), key=lambda item: item[1])[0]
        confidence = float(probabilities.get(predicted_signal, 0.0))
        return SmallCalibrationPrediction(
            predicted_signal=predicted_signal,
            confidence=confidence,
            probabilities=probabilities,
            sample_count=int(submodel.get("sample_count") or self.sample_count),
            validation_accuracy=submodel.get("validation_accuracy"),
            validation_count=int(submodel.get("validation_count") or 0),
            baseline_accuracy=submodel.get("baseline_accuracy"),
            engine=engine,
            scope=scope,
            validation_metrics=submodel.get("validation_metrics"),
            raw_signal_accuracy=submodel.get("raw_signal_accuracy"),
        )

    def _load_runtime_sklearn_model(self, scope: str, submodel: Dict[str, Any]) -> Optional[Any]:
        if scope in self._runtime_cache:
            return self._runtime_cache[scope]

        artifact_b64 = str(submodel.get("artifact_b64") or "").strip()
        if not artifact_b64:
            return None
        try:
            model = pickle.loads(base64.b64decode(artifact_b64.encode("ascii")))
        except Exception as exc:  # pragma: no cover - corrupt artifact
            logger.warning("[LearningLoop] 加载 sklearn 校准模型 artifact 失败(scope=%s): %s", scope, exc)
            return None
        self._runtime_cache[scope] = model
        return model

    def _predict_nb_probabilities(
        self,
        features: Dict[str, Any],
        class_stats: Dict[str, Dict[str, Any]],
    ) -> Dict[str, float]:
        if not class_stats:
            return {}

        vector = self._vectorize_dict(features, self.feature_names)
        log_scores: Dict[str, float] = {}
        for label, stats in class_stats.items():
            prior = max(float(stats.get("prior") or 0.0), 1e-8)
            score = math.log(prior)
            means = stats.get("means") or {}
            variances = stats.get("variances") or {}
            for feature_name in self.feature_names:
                variance = max(float(variances.get(feature_name, _VARIANCE_FLOOR)), _VARIANCE_FLOOR)
                mean = float(means.get(feature_name, 0.0))
                value = float(vector.get(feature_name, 0.0))
                score += -0.5 * math.log(2 * math.pi * variance)
                score += -((value - mean) ** 2) / (2 * variance)
            log_scores[label] = score

        max_log = max(log_scores.values())
        exp_scores = {label: math.exp(score - max_log) for label, score in log_scores.items()}
        total = sum(exp_scores.values()) or 1.0
        return {label: value / total for label, value in exp_scores.items()}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": _MODEL_VERSION,
            "trained_at_ts": self.trained_at_ts,
            "sample_count": self.sample_count,
            "feature_names": list(self.feature_names),
            "preferred_backend": self.preferred_backend,
            "provenance": dict(self.provenance),
            "submodels": self.submodels,
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> Optional["SmallCalibrationModel"]:
        if not isinstance(payload, dict):
            return None
        if int(payload.get("version") or 0) != _MODEL_VERSION:
            return None

        feature_names = payload.get("feature_names") or []
        submodels = payload.get("submodels") or {}
        if not feature_names or not submodels:
            return None
        model = cls(
            feature_names=feature_names,
            submodels=submodels,
            sample_count=int(payload.get("sample_count") or 0),
            trained_at_ts=float(payload.get("trained_at_ts") or time.time()),
            preferred_backend=str(payload.get("preferred_backend") or _TREE_BACKEND),
        )
        provenance = payload.get("provenance")
        model.provenance = dict(provenance) if isinstance(provenance, dict) else {}
        return model

    def save(self, path: str) -> None:
        model_path = Path(path)
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str) -> Optional["SmallCalibrationModel"]:
        model_path = Path(path)
        if not model_path.exists():
            return None
        try:
            payload = json.loads(model_path.read_text(encoding="utf-8"))
        except Exception as exc:  # pragma: no cover - corrupt json
            logger.warning("[LearningLoop] 加载校准模型失败: %s", exc)
            return None
        return cls.from_dict(payload)
