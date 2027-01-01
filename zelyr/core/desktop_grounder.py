"""A11y-first desktop target grounder and closed-loop transition verifier.

Integrates with :mod:`zelyr.engine.desktop_accessibility` (AT-SPI2) and
:mod:`zelyr.perception.grounding` (`[0, 1000]` normalized coordinates +
crop-zoom), degrading gracefully when AT-SPI or vision backends are absent.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from zelyr.perception.grounding import NormBox, NormPoint, ZoomCropPlan, plan_zoom_crop

_DESTRUCTIVE_LABEL_RE = re.compile(
    r"\b(delete|remove|erase|wipe|format|shutdown|reboot|power\s*off|reset|destroy|drop|kill|uninstall)\b",
    re.IGNORECASE,
)

_SOURCE_PRIORITY: Dict[str, int] = {
    "a11y": 0,
    "dom": 1,
    "crop_vision": 2,
    "shortcut": 3,
}


@dataclass(frozen=True)
class GroundTarget:
    """Resolved desktop UI target in normalized ``[0, 1000]`` coordinates."""

    name: str
    role: str
    norm_box: NormBox
    source: str
    confidence: float = 1.0
    window_title: str = ""
    shortcut: Optional[str] = None
    requires_confirmation: bool = False


@dataclass(frozen=True)
class TransitionResult:
    """Result of comparing pre- and post-action UI state."""

    verified: bool
    changed: bool
    kind: str
    detail: str
    should_retry: bool = False


def is_destructive_target(name: str, role: str = "") -> bool:
    """Return True when target name/role indicates a destructive action requiring confirmation."""
    combined = f"{name} {role}".strip()
    return bool(_DESTRUCTIVE_LABEL_RE.search(combined))


def validate_pixel_target(
    px: float,
    py: float,
    width: int,
    height: int,
    scale: float = 1.0,
) -> Tuple[bool, Optional[str]]:
    """Fail closed on out-of-bounds physical pixel coordinates."""
    eff_scale = max(0.01, float(scale))
    phys_w = max(1, int(round(width * eff_scale)))
    phys_h = max(1, int(round(height * eff_scale)))
    if px < 0 or py < 0 or px >= phys_w or py >= phys_h:
        return False, f"Coordinate ({px}, {py}) is out of bounds for {phys_w}x{phys_h}."
    return True, None


def _coerce_candidate(item: Any, default_source: str) -> Optional[GroundTarget]:
    if isinstance(item, GroundTarget):
        return item
    if not isinstance(item, Mapping):
        return None
    name = str(item.get("name") or item.get("label") or "").strip()
    if not name:
        return None
    role = str(item.get("role") or "widget").strip()
    source = str(item.get("source") or default_source).strip()
    conf = float(item.get("confidence", 1.0))
    box = item.get("norm_box")
    if isinstance(box, NormBox):
        norm_box = box
    elif isinstance(box, (tuple, list)) and len(box) == 4:
        norm_box = NormBox(float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    else:
        norm_box = NormBox(0.0, 0.0, 0.0, 0.0)
    req_conf = bool(item.get("requires_confirmation", False)) or is_destructive_target(name, role)
    return GroundTarget(
        name=name,
        role=role,
        norm_box=norm_box,
        source=source,
        confidence=max(0.0, min(1.0, conf)),
        window_title=str(item.get("window_title") or ""),
        shortcut=item.get("shortcut"),
        requires_confirmation=req_conf,
    )


def _match_score(query: str, target: GroundTarget) -> Optional[Tuple[int, int, float]]:
    q = str(query or "").strip().lower()
    if not q:
        return None
    name_l = target.name.lower()
    if name_l == q:
        text_rank = 0
    elif q in name_l:
        text_rank = 1
    else:
        q_tokens = [tok for tok in re.split(r"\s+", q) if tok]
        if not q_tokens or not all(tok in name_l or tok in target.role.lower() for tok in q_tokens):
            return None
        text_rank = 2
    src_rank = _SOURCE_PRIORITY.get(target.source, 99)
    return (src_rank, text_rank, -target.confidence)


class DesktopGrounder:
    """A11y-first desktop target resolver with crop-zoom and shortcut fallbacks."""

    def __init__(self, *, a11y_reader: Optional[Any] = None) -> None:
        self._a11y_reader = a11y_reader

    def _probe_a11y_candidates(self, query: str) -> List[GroundTarget]:
        if self._a11y_reader is None:
            return []
        try:
            raw = self._a11y_reader(query)
        except Exception:
            # Graceful no-op degradation when AT-SPI/D-Bus is unavailable.
            return []
        if not isinstance(raw, Iterable):
            return []
        out: List[GroundTarget] = []
        for item in raw:
            coerced = _coerce_candidate(item, "a11y")
            if coerced is not None:
                out.append(coerced)
        return out

    def resolve(
        self,
        query: str,
        *,
        a11y_candidates: Optional[Sequence[Any]] = None,
        dom_candidates: Optional[Sequence[Any]] = None,
        vision_candidates: Optional[Sequence[Any]] = None,
        shortcut_candidates: Optional[Sequence[Any]] = None,
        frame_size: Tuple[int, int] = (1920, 1080),
        crop_refiner: Optional[Callable[[ZoomCropPlan], Optional[NormPoint]]] = None,
    ) -> Optional[GroundTarget]:
        """Resolve ``query`` using A11y -> DOM -> Crop-Vision -> Shortcut priority."""
        pool: List[GroundTarget] = []

        if a11y_candidates is not None:
            for item in a11y_candidates:
                c = _coerce_candidate(item, "a11y")
                if c is not None:
                    pool.append(c)
        else:
            pool.extend(self._probe_a11y_candidates(query))

        for seq, src in (
            (dom_candidates, "dom"),
            (vision_candidates, "crop_vision"),
            (shortcut_candidates, "shortcut"),
        ):
            if not seq:
                continue
            for item in seq:
                c = _coerce_candidate(item, src)
                if c is not None:
                    pool.append(c)

        scored: List[Tuple[Tuple[int, int, float], GroundTarget]] = []
        for cand in pool:
            score = _match_score(query, cand)
            if score is not None:
                scored.append((score, cand))

        if not scored:
            return None

        scored.sort(key=lambda pair: pair[0])
        best = scored[0][1]

        if best.source == "crop_vision" and crop_refiner is not None:
            plan = plan_zoom_crop(best.norm_box, frame_size)
            refined_pt = crop_refiner(plan)
            if refined_pt is not None:
                refined_box = NormBox(
                    refined_pt.x - 4.0,
                    refined_pt.y - 4.0,
                    refined_pt.x + 4.0,
                    refined_pt.y + 4.0,
                )
                best = GroundTarget(
                    name=best.name,
                    role=best.role,
                    norm_box=refined_box,
                    source=best.source,
                    confidence=best.confidence,
                    window_title=best.window_title,
                    shortcut=best.shortcut,
                    requires_confirmation=best.requires_confirmation,
                )

        return best


def verify_transition(
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    expected_kind: str = "any",
    *,
    attempt: int = 0,
    max_retries: int = 2,
) -> TransitionResult:
    """Detect no-op actions and verify expected UI state transitions."""
    focus_changed = before_state.get("focused_widget") != after_state.get("focused_widget")
    title_changed = before_state.get("window_title") != after_state.get("window_title")
    window_changed = before_state.get("active_window") != after_state.get("active_window")
    modal_changed = bool(before_state.get("modal_open")) != bool(after_state.get("modal_open"))
    dom_changed = before_state.get("dom_hash") != after_state.get("dom_hash")
    screen_changed = before_state.get("screen_hash") != after_state.get("screen_hash")
    url_changed = before_state.get("url") != after_state.get("url")

    changed = any((
        focus_changed,
        title_changed,
        window_changed,
        modal_changed,
        dom_changed,
        screen_changed,
        url_changed,
    ))

    if not changed:
        return TransitionResult(
            verified=False,
            changed=False,
            kind=expected_kind,
            detail="No observable state change after action (no-op detected).",
            should_retry=attempt < max_retries,
        )

    kind_l = str(expected_kind or "any").strip().lower()
    kind_checks = {
        "any": changed,
        "focus": focus_changed,
        "title": title_changed or window_changed,
        "modal": modal_changed,
        "hash": dom_changed or screen_changed,
        "navigation": url_changed or title_changed or dom_changed,
    }
    ok = bool(kind_checks.get(kind_l, changed))
    return TransitionResult(
        verified=ok,
        changed=True,
        kind=kind_l,
        detail="Transition verified." if ok else f"State changed, but expected '{kind_l}' transition did not occur.",
        should_retry=(not ok) and (attempt < max_retries),
    )


__all__ = [
    "DesktopGrounder",
    "GroundTarget",
    "TransitionResult",
    "is_destructive_target",
    "validate_pixel_target",
    "verify_transition",
]
