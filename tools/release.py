#!/usr/bin/env python3
"""Build the plugin's release ZIP and the files that make this repository a ZenPM source.

    python3 tools/release.py            build dist/, rewrite manifest.json and zenpm/versions.json
    python3 tools/release.py --check    change nothing; fail if those files don't match the plugin
    python3 tools/release.py --check --live
                                        also download what ZenPM would: the release ZIP and the published
                                        manifest.json and versions.json must be exactly what is here

The version is the one in grimmory-pair.koplugin/_meta.lua; the release tag is "v" + that version.
The ZIP is built without compression and with fixed timestamps, so the same plugin files give the same
bytes on any machine: the size and SHA-256 written here are also true for the ZIP the release workflow
builds from the tag.

ZenPM reads manifest.json from the repository's address (GitHub Pages or raw.githubusercontent.com),
then downloads the ZIP named in it from the GitHub release. Format: ZenPM's "Repository Manifest
Contract (v1)", docs/architecture/repository-index.md in xZenLabs/zen-pm.

Standard library only.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import io
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = "grimmory-pair.koplugin"   # folder in this repository and on the device
ASSET = PLUGIN + ".zip"             # release asset; ZenPM looks for "*.koplugin.zip"
PACKAGE_ID = "grimmory-pair"        # what ZenPM's default catalog would derive from the repository name
MANIFEST = ROOT / "manifest.json"
VERSIONS = ROOT / "zenpm" / "versions.json"
ZIP_TIME = (2020, 1, 1, 0, 0, 0)    # fixed, so the ZIP is reproducible


def plugin_meta() -> dict:
    text = (ROOT / PLUGIN / "_meta.lua").read_text(encoding="utf-8")

    def field(name: str) -> str:
        match = re.search(name + r'\s*=\s*(?:_\()?"([^"]+)"', text)
        if not match:
            raise SystemExit(f"no {name} in {PLUGIN}/_meta.lua")
        return match.group(1)

    return {"version": field("version"), "name": field("fullname"), "description": field("description")}


def build_zip() -> bytes:
    """Only the plugin folder, under its own name: that is the directory ZenPM installs. The licence
    travels with it, as LICENSE inside the folder (the repository keeps one copy, at its root)."""
    files = [p for p in (ROOT / PLUGIN).rglob("*") if p.is_file() and not p.name.startswith(".")]
    if not any(p.name == "main.lua" for p in files):
        raise SystemExit(f"{PLUGIN}/main.lua is missing")
    licence = ROOT / "LICENSE"
    if not licence.is_file():
        raise SystemExit("LICENSE is missing at the repository root")
    entries = {path.relative_to(ROOT).as_posix(): path.read_bytes() for path in files}
    entries[f"{PLUGIN}/LICENSE"] = licence.read_bytes()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, ZIP_TIME)
            info.external_attr = 0o644 << 16
            archive.writestr(info, entries[name])
    return buffer.getvalue()


def release_entry(tag: str, source: str, data: bytes) -> dict:
    return {"tag_name": tag, "name": f"Pair with Grimmory {tag[1:]}", "assets": [{
        "name": ASSET, "url": f"{source}/releases/download/{tag}/{ASSET}",
        "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest()}]}


def manifest(meta: dict, owner: str, repo: str, source: str, data: bytes, published_at: str) -> dict:
    tag = "v" + meta["version"]
    return {
        "schema_version": "1",
        "repo": {"id": owner, "name": f"{owner}'s KOReader plugins", "url": f"https://{owner}.github.io/{repo}/"},
        "packages": [{
            "id": PACKAGE_ID,
            "name": meta["name"],
            "version": meta["version"],
            "description": meta["description"],
            "author": owner,
            "category": "utility",
            "platforms": ["koreader"],
            "dependencies": [],
            "size": str(len(data)),
            "source": source,
            "source_type": "release",
            "source_asset": ASSET,
            "plugin_module": PACKAGE_ID,
            "published_at": published_at,
            "readme_url": "README.md",
            "versions_url": VERSIONS.relative_to(ROOT).as_posix(),
            "assets": [{"arch": "any", "asset": ASSET, "size": str(len(data)),
                        "url": f"{source}/releases/download/{tag}/{ASSET}"}],
        }],
    }


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "grimmory-pair-release-check"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def live_problems(committed: dict, releases: dict, data: bytes, wait: int) -> list[str]:
    """What ZenPM would get right now, compared with what is committed and built here. The release ZIP is
    there as soon as the release exists; the published copies of the two JSON files follow a push by a
    minute or two (GitHub Pages), so those are retried until `wait` seconds have passed."""
    package = committed["packages"][0]
    problems = []
    asset_url = package["assets"][0]["url"]
    try:
        published = fetch(asset_url)
        if published != data:
            problems.append(f"{asset_url} is not the ZIP built from this commit "
                            f"(published sha256 {hashlib.sha256(published).hexdigest()[:16]}…, {len(published)} bytes)")
    except (urllib.error.URLError, OSError) as e:
        problems.append(f"{asset_url}: {e}")

    base = committed["repo"]["url"].rstrip("/") + "/"
    wanted = {"manifest.json": committed, package["versions_url"]: releases}
    deadline = time.monotonic() + wait
    while True:
        stale = []
        for name, expected in wanted.items():
            try:
                if json.loads(fetch(base + name)) != expected:
                    stale.append(f"{base}{name} differs from the committed {name}")
            except (urllib.error.URLError, OSError, ValueError) as e:
                stale.append(f"{base}{name}: {e}")
        if not stale or time.monotonic() >= deadline:
            return problems + stale
        time.sleep(15)


def load(path: pathlib.Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def dump(path: pathlib.Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--owner", default="bdurrow", help="GitHub user or organisation that owns the repository")
    parser.add_argument("--repo", default=PLUGIN, help="repository name (must contain 'koplugin' for ZenPM's catalog)")
    parser.add_argument("--check", action="store_true", help="verify the committed files instead of writing them")
    parser.add_argument("--tag", help="with --check: the tag being released; must be 'v' + the plugin's version")
    parser.add_argument("--live", action="store_true", help="with --check: also compare with what is published")
    parser.add_argument("--wait", type=int, default=300, metavar="SECONDS",
                        help="with --live: how long to wait for the published JSON files to catch up (default 300)")
    args = parser.parse_args()
    if (args.tag or args.live) and not args.check:
        parser.error("--tag and --live go with --check")

    meta = plugin_meta()
    tag = "v" + meta["version"]
    source = f"https://github.com/{args.owner}/{args.repo}"
    data = build_zip()
    entry = release_entry(tag, source, data)

    out = ROOT / "dist" / ASSET
    out.parent.mkdir(exist_ok=True)
    out.write_bytes(data)

    old_manifest = load(MANIFEST, {})
    old_package = (old_manifest.get("packages") or [{}])[0]
    old_releases = load(VERSIONS, {"releases": []}).get("releases", [])

    if args.check:
        problems = []
        if args.tag and args.tag != tag:
            problems.append(f"tag {args.tag} but {PLUGIN}/_meta.lua says {meta['version']}")
        fresh = manifest(meta, args.owner, args.repo, source, data, old_package.get("published_at", ""))
        if old_manifest != fresh:
            problems.append("manifest.json doesn't match the plugin: run tools/release.py and commit")
        if entry not in old_releases:
            problems.append(f"zenpm/versions.json has no matching entry for {tag}: run tools/release.py and commit")
        for page in ("README.md", "index.html"):
            text = (ROOT / page).read_text(encoding="utf-8")
            named = set(re.findall(r"github\.com/([A-Za-z0-9-]+)/" + re.escape(args.repo), text))
            named |= set(re.findall(r"https://([A-Za-z0-9-]+)\.github\.io/" + re.escape(args.repo), text))
            if named != {args.owner}:
                problems.append(f"{page} links to {sorted(named)} but the repository owner is {args.owner}")
        if args.live and not problems:
            problems = live_problems(old_manifest, load(VERSIONS, {}), data, args.wait)
        for problem in problems:
            print("FAIL:", problem, file=sys.stderr)
        if not problems:
            print(f"ok: {tag}, {ASSET} {len(data)} bytes, {entry['assets'][0]['digest']}"
                  + (" (published copies match)" if args.live else ""))
        return 1 if problems else 0

    # A release keeps its publication time when it is rebuilt unchanged.
    same = old_package.get("version") == meta["version"] and entry in old_releases
    published_at = old_package.get("published_at") if same else None
    published_at = published_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dump(MANIFEST, manifest(meta, args.owner, args.repo, source, data, published_at))
    dump(VERSIONS, {"releases": [entry] + [r for r in old_releases if r.get("tag_name") != tag]})
    print(f"built dist/{ASSET} ({len(data)} bytes) and wrote manifest.json, zenpm/versions.json for {tag}")
    print("next: commit, then  git tag", tag, " and push the branch and the tag")
    return 0


if __name__ == "__main__":
    sys.exit(main())
