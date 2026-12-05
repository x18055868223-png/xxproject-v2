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
        lines = [f"# Hand Evidence ({context.get('dossier_id', '')} / {context.get('hand_id', '')})", ""]
        for case, card in zip(cases, cards):
            side = str((card or {}).get("side") or "").upper()
            c_key = (card or {}).get("contract_key") or ""
            idx = (card or {}).get("index_usd")
            lines.append(f"## {side} {c_key} (Index={idx})")
            layers = (case or {}).get("layers") or {}
            lines.append(json.dumps(layers, ensure_ascii=False, sort_keys=True))
            lines.append("")
        return "\n".join(lines)


register_plugin(DefaultCognitivePlugin())
