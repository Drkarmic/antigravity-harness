"""Filesystem-backed Blackboard enforcing Pass-by-Reference artifact handoffs.

Nodes never pass raw multi-kilobyte text directly to each other. Instead, every
input prompt, intermediate research note, plan, diff, or metrics file is stored
under a run-scoped workspace directory and referenced solely by its Path.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ArtifactRef:
    key: str
    path: str
    producer: str
    sha256: str
    size_bytes: int
    created_at: str

    @property
    def file_path(self) -> Path:
        return Path(self.path)


class Blackboard:
    """Manages pass-by-reference artifacts and run metadata on disk."""

    def __init__(self, workspace_dir: Path, run_id: str) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.run_id = run_id
        self.run_dir = self.workspace_dir / "runs" / run_id
        self.artifacts_dir = self.run_dir / "artifacts"
        self.inputs_dir = self.run_dir / "inputs"
        self.manifest_path = self.run_dir / "blackboard_manifest.json"

        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.inputs_dir.mkdir(parents=True, exist_ok=True)
        self._refs: dict[str, ArtifactRef] = {}
        self._load_manifest()

    def _load_manifest(self) -> None:
        if not self.manifest_path.exists():
            return
        raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        for key, item in raw.get("artifacts", {}).items():
            self._refs[key] = ArtifactRef(**item)

    def _save_manifest(self) -> None:
        payload = {
            "run_id": self.run_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "artifacts": {k: asdict(v) for k, v in self._refs.items()},
        }
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.manifest_path)

    @staticmethod
    def _sha256(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def write_text_artifact(
        self,
        key: str,
        filename: str,
        content: str,
        producer: str,
    ) -> ArtifactRef:
        target = self.artifacts_dir / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return self.register_file(key=key, path=target, producer=producer, copy_into_run=False)

    def write_json_artifact(
        self,
        key: str,
        filename: str,
        data: Any,
        producer: str,
    ) -> ArtifactRef:
        return self.write_text_artifact(
            key=key,
            filename=filename,
            content=json.dumps(data, indent=2, ensure_ascii=False),
            producer=producer,
        )

    def register_file(
        self,
        key: str,
        path: Path,
        producer: str,
        copy_into_run: bool = True,
    ) -> ArtifactRef:
        src = Path(path).resolve()
        if not src.exists():
            raise FileNotFoundError(f"Artifact file does not exist: {src}")

        dest = src
        if copy_into_run and self.artifacts_dir not in src.parents:
            dest = self.artifacts_dir / src.name
            shutil.copy2(src, dest)

        ref = ArtifactRef(
            key=key,
            path=str(dest),
            producer=producer,
            sha256=self._sha256(dest),
            size_bytes=dest.stat().st_size,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self._refs[key] = ref
        self._save_manifest()
        return ref

    def get(self, key: str) -> ArtifactRef:
        if key not in self._refs:
            raise KeyError(f"Artifact key not found on blackboard: {key}")
        return self._refs[key]

    def has(self, key: str) -> bool:
        return key in self._refs

    def list_refs(self) -> dict[str, ArtifactRef]:
        return dict(self._refs)

    def build_node_input_manifest(
        self,
        node_id: str,
        prompt: str,
        dependency_keys: list[str],
        extra: dict[str, Any] | None = None,
    ) -> Path:
        """Create a compact JSON/Markdown input pointer file for a downstream node.

        Downstream adapters receive ONLY this file path (and the paths listed inside),
        never concatenated raw contents of upstream artifacts.
        """
        dep_pointers = {}
        for k in dependency_keys:
            ref = self.get(k)
            dep_pointers[k] = {
                "path": ref.path,
                "size_bytes": ref.size_bytes,
                "sha256": ref.sha256[:12],
                "producer": ref.producer,
            }

        payload = {
            "run_id": self.run_id,
            "node_id": node_id,
            "instruction": prompt,
            "input_artifacts": dep_pointers,
            "extra": extra or {},
        }
        out_path = self.inputs_dir / f"{node_id}_input.json"
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return out_path
