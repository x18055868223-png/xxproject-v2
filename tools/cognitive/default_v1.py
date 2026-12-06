"""Default neutral cognitive plugin wrapping frozen market/evidence rendering."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from . import register_plugin


_DEFAULT_PROMPT_PATH = (
    Path(__file__).resolve().parents[2] / "deploy" / "player_dossier" / "initial_prompt.json"
)


class DefaultCognitivePlugin:
    name = "default_v1"
    version = "player_initial_system@1.6-underwriting"
    include_cognitive_notes = True

    def __init__(self, prompt_path: Path | None = None) -> None:
        self._prompt_path = prompt_path or _DEFAULT_PROMPT_PATH

    def system_prompt(self, context: Mapping[str, Any]) -> str:
        ctx_pf = context.get("prompt_file") if isinstance(context, Mapping) else None
        if ctx_pf:
            raw_pf = str(ctx_pf).strip()
            pf = Path(raw_pf)
            if not pf.is_absolute() and not pf.is_file():
                repo_pf = Path(__file__).resolve().parents[2] / pf
                if repo_pf.is_file():
                    pf = repo_pf
            if not pf.is_file():
                raise FileNotFoundError(f"prompt_file not found: {raw_pf}")
            doc = json.loads(pf.read_bytes().decode("utf-8"))
            if isinstance(doc, Mapping) and doc.get("system_prompt"):
                return str(doc["system_prompt"])
            raise ValueError(f"prompt_file missing system_prompt: {raw_pf}")
        if self._prompt_path.is_file():
            doc = json.loads(self._prompt_path.read_bytes().decode("utf-8"))
            if isinstance(doc, Mapping) and doc.get("system_prompt"):
                return str(doc["system_prompt"])
        return (
            "你是承保影子牌手。阅读冻结牌面，调用 deliver_verdict 输出 Accept、Reject 或 Unknown。"
        )

    def render_evidence(self, source: Mapping[str, Any], context: Mapping[str, Any]) -> str:
        cases = source.get("cases") or []
        cards = source.get("cards") or []
        try:
            try:
                from .. import astra_player_input_v1 as player_input
            except ImportError:
                import astra_player_input_v1 as player_input
        except ImportError:
            player_input = None

        if player_input is not None and cases and len(cases) == len(cards):
            by_side: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
            for case, card in zip(cases, cards):
                side = str((card or {}).get("side") or "").lower()
                if side in {"put", "call"} and isinstance(case, Mapping) and isinstance(card, Mapping):
                    by_side[side] = (case, card)
            if by_side:
                put_case, put_card = by_side.get("put", (None, None))
                call_case, call_card = by_side.get("call", (None, None))
                try:
                    return player_input.build_input(
                        put_case,
                        call_case,
                        put_card,
                        call_card,
                        input_profile="p0_strict@1",
                        absent_sides=source.get("absent_sides"),
                    )
                except player_input.HandNotDealt:
                    raise
                except (ValueError, KeyError, TypeError):
                    pass

        lines = [f"# Hand Evidence ({context.get('dossier_id', '')} / {context.get('hand_id', '')})", ""]
        readiness = source.get("readiness_status")
        absent_sides = source.get("absent_sides")
        if readiness == "MARKET_SINGLE_SIDE_ONLY" or (isinstance(absent_sides, Mapping) and absent_sides):
            lines.append(f"readiness_status: {readiness or 'MARKET_SINGLE_SIDE_ONLY'}")
            if isinstance(absent_sides, Mapping):
                for abs_side, proof in sorted(absent_sides.items()):
                    if isinstance(proof, Mapping):
                        reason = proof.get("reason") or proof.get("status") or "absent"
                        lines.append(f"## {str(abs_side).upper()} ABSENT ({proof.get('status', 'gap')}): {reason}")
                    else:
                        lines.append(f"## {str(abs_side).upper()} ABSENT: {proof}")
            lines.append("")
        for case, card in zip(cases, cards):
            side = str((card or {}).get("side") or "").upper()
            c_key = (card or {}).get("contract_key") or ""
            idx = (card or {}).get("index_usd")
            lines.append(f"## {side} {c_key} (Index={idx})")
            raw_layers = (case or {}).get("layers") or {}
            # Strip L8* recommendation/decision-path layers so raw engine outputs never leak into cognitive input.
            safe_layers = (
                {k: v for k, v in raw_layers.items() if not str(k).startswith("L8")}
                if isinstance(raw_layers, Mapping)
                else raw_layers
            )
            lines.append(json.dumps(safe_layers, ensure_ascii=False, sort_keys=True))
            lines.append("")
        return "\n".join(lines)


register_plugin(DefaultCognitivePlugin())
