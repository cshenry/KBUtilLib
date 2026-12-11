"""KIND registration for the Clearinghouse Explorer."""

from pathlib import Path

from ..koros_arc_store import CONTRACT_VERSION
from ..models_and_analyses.kind_manifest import (
    MANIFEST_TYPE,
    refresh_plugin_union,
    resolve_king_root,
    resolve_manifest_dir,
    write_app_manifest,
)
from . import APP_ID


def manifest_filename():
    return f"{APP_ID}.json"


def build_manifest():
    return {
        "type": MANIFEST_TYPE,
        "id": APP_ID,
        "title": "Clearinghouse Explorer",
        "description": (
            "Browse and verify the KBase clearinghouse: genomes, genes, proteins, "
            "functions, ontology terms and every link between them."
        ),
        "contract_version": CONTRACT_VERSION,
        "launch": {
            "cmd": [APP_ID, "serve", "--port", "{port}", "--root-path", "{proxy_path}"],
            "ready_probe": {"path": "/health", "timeout_s": 45},
        },
        "embed": "iframe",
        "port_strategy": "allocate",
        "singleton": True,
    }


def register_manifest(plugins_dir=None, king_root=None, apps_dir=None):
    directory = Path(plugins_dir) if plugins_dir is not None else resolve_manifest_dir(apps_dir)
    root = Path(king_root) if king_root is not None else resolve_king_root()
    if directory.resolve().parts[-2:] == ("king", "plugins"):
        raise ValueError("Choose a plugin union directory outside king/plugins")
    path = write_app_manifest(directory, build_manifest())
    linked = refresh_plugin_union(plugins_dir=directory, king_root=root)
    return {
        "manifest_path": str(path),
        "plugins_dir": str(directory),
        "king_root": str(root) if root is not None else None,
        "linked_upstream": linked,
    }
