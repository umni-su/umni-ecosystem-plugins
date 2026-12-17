#!/usr/bin/env python3
"""Собрать ZIP плагина и обновить index.json магазина."""

import argparse
import hashlib
import json
import os
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {"__pycache__", ".venv", ".git", ".idea", "tests"}
SKIP_FILES = {".DS_Store"}
REPO_URL = "https://github.com/umni-su/umni-ecosystem-plugins"


def build_zip(plugin_id: str, plugin_dir: Path, version: str, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / f"{plugin_id}-{version}.zip"
    files = []
    for path in sorted(plugin_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(plugin_dir)
        if any(part in SKIP_DIRS for part in rel.parts) or path.name in SKIP_FILES:
            continue
        files.append((rel, path))
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, path in files:
            info = zipfile.ZipInfo(f"{plugin_id}/{rel.as_posix()}", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes())
    return zip_path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_manifest(plugin_dir: Path) -> dict:
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        raise SystemExit(f"Не найден {manifest_path}")
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def update_index(manifest: dict, version: str, zip_path: Path, changelog: str) -> dict:
    index_path = ROOT / "index.json"
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
    else:
        index = {"schema": 1, "plugins": []}
    index["schema"] = 1
    index["generated_at"] = datetime.now(timezone.utc).isoformat()
    plugins = index.setdefault("plugins", [])
    plugin_id = manifest["id"]
    plugin_dir = ROOT / "plugins" / plugin_id
    readme_path = plugin_dir / "README.md"
    description = readme_path.read_text(encoding="utf-8") if readme_path.is_file() else manifest.get("description", "")
    icon_rel = manifest.get("icon") or "logo.png"
    icon_url = f"https://raw.githubusercontent.com/umni-su/umni-ecosystem-plugins/main/plugins/{plugin_id}/{icon_rel}" if (plugin_dir / icon_rel).is_file() else None
    screenshots = [
        f"https://raw.githubusercontent.com/umni-su/umni-ecosystem-plugins/main/plugins/{plugin_id}/{item}"
        for item in manifest.get("screenshots", [])
        if (plugin_dir / item).is_file()
    ]
    download_url = f"{REPO_URL}/releases/download/{plugin_id}-v{version}/{zip_path.name}"
    entry = {
        "id": plugin_id,
        "display_name": manifest.get("display_name") or plugin_id,
        "summary": manifest.get("description") or "",
        "description": description,
        "author": manifest.get("author") or "",
        "homepage": manifest.get("homepage") or manifest.get("url"),
        "repository": manifest.get("repository") or f"{REPO_URL}/tree/main/plugins/{plugin_id}",
        "icon_url": icon_url,
        "screenshots": screenshots,
        "tags": manifest.get("tags") or [],
        "versions": [],
    }
    existing = next((p for p in plugins if p.get("id") == plugin_id), None)
    if existing:
        existing.update({k: v for k, v in entry.items() if k != "versions"})
        existing_versions = existing.get("versions") or []
    else:
        existing = entry
        existing_versions = []
        plugins.append(existing)
    version_entry = {
        "version": version,
        "api_version": manifest.get("api_version", 1),
        "min_ecosystem_version": manifest.get("min_ecosystem_version"),
        "download_url": download_url,
        "sha256": sha256_file(zip_path),
        "size": zip_path.stat().st_size,
        "published_at": datetime.now(timezone.utc).isoformat(),
        "changelog": changelog or f"Версия {version}",
    }
    existing_versions = [v for v in existing_versions if v.get("version") != version]
    existing_versions.append(version_entry)
    existing_versions.sort(key=lambda v: v.get("version", ""))
    existing["versions"] = existing_versions
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return version_entry


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("plugin_id")
    parser.add_argument("--version")
    parser.add_argument("--changelog", default="")
    parser.add_argument("--output-dir", default=str(ROOT / "dist"))
    parser.add_argument("--github-output", action="store_true")
    args = parser.parse_args()

    plugin_dir = ROOT / "plugins" / args.plugin_id
    manifest = load_manifest(plugin_dir)
    if manifest.get("id") != args.plugin_id:
        raise SystemExit("id в plugin.json не совпадает с аргументом")
    version = args.version or manifest.get("version")
    if not version:
        raise SystemExit("Не указана версия")
    if version != manifest.get("version"):
        raise SystemExit(f"Версия {version} не совпадает с plugin.json ({manifest.get('version')})")

    zip_path = build_zip(args.plugin_id, plugin_dir, version, Path(args.output_dir))
    version_entry = update_index(manifest, version, zip_path, args.changelog)
    print(f"{zip_path} sha256={version_entry['sha256']}")
    if args.github_output:
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(f"zip_path={zip_path}\n")
                f.write(f"zip_name={zip_path.name}\n")
                f.write(f"sha256={version_entry['sha256']}\n")
                f.write(f"plugin_id={args.plugin_id}\n")
                f.write(f"version={version}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
