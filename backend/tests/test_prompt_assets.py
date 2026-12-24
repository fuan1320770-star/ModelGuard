from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from app.bootstrap import ensure_schema_columns, ensure_schema_indexes
from app.config import Settings
from app.main import create_app
from app.models import (
    AssetUsage,
    Base,
    EvalDataset,
    EvalRun,
    EvalTrialResult,
    PromptVersion,
    Provider,
    Trace,
)
from app.schemas import PromptVersionCreate
from app.serializers import trace_detail
from app.services.prompt_packages import (
    PackageFile,
    PromptPackageError,
    build_manifest,
    collect_orphan_packages,
    normalize_package_files,
    packages_root,
    store_package,
)
from app.services.prompt_service import (
    PromptValidationError,
    create_prompt_version,
    record_asset_usage,
)
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as test_client:
        yield test_client


def _b64(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return base64.b64encode(raw).decode("ascii")


def _key(client: TestClient) -> str:
    return client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text().strip()


def _auth(client: TestClient) -> dict[str, str]:
    return {"Authorization": f"Bearer {_key(client)}"}


def _create_asset(
    client: TestClient,
    name: str,
    *,
    asset_type: str = "skill",
    workspace_id: str = "ws_default",
    description: str = "",
) -> dict[str, Any]:
    response = client.post(
        "/api/prompts",
        json={
            "name": name,
            "asset_type": asset_type,
            "description": description,
            "workspace_id": workspace_id,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _create_version(client: TestClient, asset_id: str, payload: dict[str, Any]):
    return client.post(f"/api/prompts/{asset_id}/versions", json=payload)


def test_skill_package_store_manifest_and_readback(client: TestClient):
    asset = _create_asset(client, "skill-pytest-triage")
    skill_md = "# Triage\nAlways read {{target_file}} first.\n"
    script = "print('triage')\n"
    reference = "reference docs"
    payload = {
        "trigger_description": "Use when pytest fails",
        "trigger_keywords": ["pytest", "failure"],
        "declared_tools": ["load_skill", "read_file"],
        "change_note": "initial package",
        "created_by": "tester",
        "package_files": [
            {"path": "scripts/check.py", "content": script, "executable": True},
            {"path": "SKILL.md", "content": skill_md},
            {
                "path": "docs/ref.md",
                "content_base64": _b64(reference),
                "sha256": hashlib.sha256(reference.encode()).hexdigest(),
            },
        ],
    }
    response = _create_version(client, asset["id"], payload)
    assert response.status_code == 201, response.text
    body = response.json()
    version = body["version"]
    assert version["version"] == "v1"
    assert version["content"] == skill_md
    assert version["trigger_description"] == "Use when pytest fails"
    assert version["trigger_keywords"] == ["pytest", "failure"]
    assert version["declared_tools"] == ["load_skill", "read_file"]
    assert version["change_note"] == "initial package"
    assert version["created_by"] == "tester"
    assert version["tokenizer_id"] == "approx-chars-div4@v1"
    assert version["token_count"] == max(1, (len(skill_md) + 3) // 4)
    assert len(version["content_hash"]) == 64

    manifest = version["package_manifest"]
    assert [entry["path"] for entry in manifest] == ["SKILL.md", "docs/ref.md", "scripts/check.py"]
    assert manifest[0]["size"] == len(skill_md.encode())
    assert manifest[0]["sha256"] == hashlib.sha256(skill_md.encode()).hexdigest()
    assert manifest[2]["executable"] is True
    assert manifest[0]["media_type"]

    package_hash = version["package_ref"].removeprefix("pkg/")
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert package_hash == hashlib.sha256(canonical).hexdigest()
    assert body["asset"]["active_version_id"] == version["id"]

    stored_dir = packages_root(client.app.state.settings) / "pkg" / package_hash
    assert (stored_dir / "SKILL.md").read_bytes() == skill_md.encode()

    package_response = client.get(f"/api/prompts/{asset['id']}/versions/v1/package")
    assert package_response.status_code == 200, package_response.text
    package_body = package_response.json()
    assert package_body["package_hash"] == package_hash
    assert package_body["manifest"] == manifest
    files = {entry["path"]: entry for entry in package_body["files"]}
    assert files["SKILL.md"]["text"] == skill_md
    assert files["docs/ref.md"]["text"] == reference
    assert base64.b64decode(files["scripts/check.py"]["content_base64"]).decode() == script

    # Same files uploaded in another order dedupe to the same content-addressed package.
    other = _create_asset(client, "skill-pytest-triage-copy")
    reordered = list(reversed(payload["package_files"]))
    second = _create_version(client, other["id"], {"package_files": reordered})
    assert second.status_code == 201
    assert second.json()["version"]["package_ref"] == version["package_ref"]
    assert second.json()["version"]["package_manifest"] == manifest

    detail = client.get(f"/api/prompts/{asset['id']}").json()
    assert detail["version_count"] == 1
    assert detail["versions"][0]["version"] == "v1"


@pytest.mark.parametrize(
    "bad_path",
    [
        "../etc/passwd",
        "a/../../b",
        "/abs/path.txt",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "a\\b.txt",
        "dir/./file.txt",
        "a//b.txt",
        "dir/file.txt:ads",
        "CON.txt",
        " leading.txt",
        "trailing.txt ",
        "bad\x01name.txt",
    ],
)
def test_skill_package_rejects_unsafe_paths(client: TestClient, bad_path: str):
    asset = _create_asset(client, "skill-unsafe")
    response = _create_version(
        client,
        asset["id"],
        {
            "package_files": [
                {"path": "SKILL.md", "content": "safe entry"},
                {"path": bad_path, "content": "x"},
            ]
        },
    )
    assert response.status_code == 422, response.text


def test_skill_package_rejects_symlink_and_duplicate_entries(client: TestClient):
    asset = _create_asset(client, "skill-unsafe-kind")
    symlink = _create_version(
        client,
        asset["id"],
        {
            "package_files": [
                {"path": "SKILL.md", "content": "safe entry"},
                {"path": "link.txt", "content": "x", "kind": "symlink"},
            ]
        },
    )
    assert symlink.status_code == 422
    assert "symlink" in symlink.json()["detail"]

    duplicate = _create_version(
        client,
        asset["id"],
        {
            "package_files": [
                {"path": "SKILL.md", "content": "safe entry"},
                {"path": "SKILL.md", "content": "second copy"},
            ]
        },
    )
    assert duplicate.status_code == 422
    assert "duplicate" in duplicate.json()["detail"]


def test_version_validation_rules(client: TestClient):
    skill = _create_asset(client, "skill-rules")

    missing_entry = _create_version(client, skill["id"], {"package_files": [{"path": "readme.md", "content": "hi"}]})
    assert missing_entry.status_code == 422
    assert "SKILL.md" in missing_entry.json()["detail"]

    empty = _create_version(client, skill["id"], {"content": "   "})
    assert empty.status_code == 422

    empty_package = _create_version(client, skill["id"], {"package_files": []})
    assert empty_package.status_code == 422

    ok = _create_version(client, skill["id"], {"package_files": [{"path": "SKILL.md", "content": "from file"}]})
    assert ok.status_code == 201

    mismatch = _create_version(
        client,
        skill["id"],
        {"content": "different", "package_files": [{"path": "SKILL.md", "content": "from file"}]},
    )
    assert mismatch.status_code == 422
    assert "SKILL.md" in mismatch.json()["detail"]

    bad_sha = _create_version(
        client,
        skill["id"],
        {"package_files": [{"path": "SKILL.md", "content": "x", "sha256": "0" * 64}]},
    )
    assert bad_sha.status_code == 422

    prompt = _create_asset(client, "prompt-rules", asset_type="prompt")
    assert _create_version(client, prompt["id"], {}).status_code == 422
    assert _create_version(client, prompt["id"], {"content": "   "}).status_code == 422
    with_package = _create_version(
        client,
        prompt["id"],
        {"content": "hello", "package_files": [{"path": "SKILL.md", "content": "x"}]},
    )
    assert with_package.status_code == 422


def _zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o100644 & 0xFFFF) << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def test_package_zip_parse_and_create_version(client: TestClient):
    archive = _zip_bytes(
        [
            ("my-skill/SKILL.md", b"# My Skill\n"),
            ("my-skill/scripts/run.sh", b"echo ok\n"),
            ("__MACOSX/my-skill/._SKILL.md", b"junk"),
        ]
    )
    parsed = client.post(
        "/api/prompts/package-files/parse",
        content=archive,
        headers={"Content-Type": "application/zip"},
    )
    assert parsed.status_code == 200
    payload = parsed.json()
    assert payload["count"] == 2
    assert [item["path"] for item in payload["files"]] == ["SKILL.md", "scripts/run.sh"]
    assert base64.b64decode(payload["files"][0]["content_base64"]) == b"# My Skill\n"

    asset = _create_asset(client, "skill-zip")
    created = _create_version(
        client,
        asset["id"],
        {"package_files": [{key: item[key] for key in ("path", "content_base64")} for item in payload["files"]]},
    )
    assert created.status_code == 201
    version = created.json()["version"]
    assert version["package_ref"].startswith("pkg/")
    assert [entry["path"] for entry in version["package_manifest"]] == ["SKILL.md", "scripts/run.sh"]

    invalid = client.post(
        "/api/prompts/package-files/parse",
        content=b"not a zip",
        headers={"Content-Type": "application/zip"},
    )
    assert invalid.status_code == 422
    traversal = _zip_bytes([("../escape.md", b"nope")])
    blocked = client.post(
        "/api/prompts/package-files/parse",
        content=traversal,
        headers={"Content-Type": "application/zip"},
    )
    assert blocked.status_code == 422


def test_package_size_and_count_limits(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        prompt_package_max_files=2,
        prompt_package_max_file_bytes=8,
        prompt_package_max_total_bytes=12,
        prompt_package_max_path_length=16,
    )
    ok = normalize_package_files(
        [{"path": "a", "content": "123456"}, {"path": "b", "content": "123456"}],
        settings,
    )
    assert [entry.path for entry in ok] == ["a", "b"]
    with pytest.raises(PromptPackageError, match="more than 2 files"):
        normalize_package_files(
            [{"path": "a", "content": "1"}, {"path": "b", "content": "1"}, {"path": "c", "content": "1"}],
            settings,
        )
    with pytest.raises(PromptPackageError, match="exceeds 8 bytes"):
        normalize_package_files([{"path": "a", "content": "123456789"}], settings)
    with pytest.raises(PromptPackageError, match="total size"):
        normalize_package_files(
            [{"path": "a", "content": "12345678"}, {"path": "b", "content": "12345"}],
            settings,
        )
    with pytest.raises(PromptPackageError, match="exceeds 16 characters"):
        normalize_package_files([{"path": "a/" + "b" * 20, "content": "x"}], settings)


def test_package_integrity_detection_and_orphan_gc(client: TestClient):
    settings: Settings = client.app.state.settings
    asset = _create_asset(client, "skill-integrity")
    created = _create_version(client, asset["id"], {"content": "SKILL v1\n"}).json()["version"]
    package_hash = created["package_ref"].removeprefix("pkg/")
    stored = packages_root(settings) / "pkg" / package_hash
    skill_file = stored / "SKILL.md"
    os.chmod(skill_file, 0o644)
    skill_file.write_text("tampered", encoding="utf-8")

    response = client.get(f"/api/prompts/{asset['id']}/versions/v1/package")
    assert response.status_code == 409
    assert "integrity" in response.json()["detail"]

    # Re-uploading identical content must not silently accept the corrupted store.
    duplicate = _create_asset(client, "skill-integrity-reupload")
    again = _create_version(client, duplicate["id"], {"content": "SKILL v1\n"})
    assert again.status_code == 422
    assert "integrity" in again.json()["detail"]

    files = [PackageFile(path="SKILL.md", data=b"orphan package")]
    manifest, orphan_hash = build_manifest(files)
    orphan_ref = store_package(settings, files, manifest, orphan_hash)
    orphan_dir = packages_root(settings) / "pkg" / orphan_hash
    assert orphan_dir.is_dir()

    factory = client.app.state.session_factory
    with factory() as db:
        assert collect_orphan_packages(db, settings, min_age_seconds=3600) == []
        removed = collect_orphan_packages(db, settings, min_age_seconds=0)
        assert removed == [orphan_ref]
        assert not orphan_dir.exists()
        assert created["package_ref"] not in removed
        assert stored.is_dir()


def test_prompt_asset_crud_and_workspace_isolation(client: TestClient):
    created = client.post(
        "/api/prompts",
        json={"name": "coding-agent-system", "asset_type": "prompt", "description": "system prompt"},
    )
    assert created.status_code == 201
    data = created.json()
    assert data["status"] == "active"
    assert data["routing_key"] == "session_id"
    assert data["canary_percent"] == 0
    assert data["routing_revision"] == 0
    assert data["active_version_id"] is None

    duplicate = client.post("/api/prompts", json={"name": "coding-agent-system", "asset_type": "prompt"})
    assert duplicate.status_code == 409

    other_workspace = _create_asset(client, "coding-agent-system", asset_type="prompt", workspace_id="ws_other")
    assert other_workspace["workspace_id"] == "ws_other"

    skill = _create_asset(client, "skill-a")
    default_items = client.get("/api/prompts").json()["items"]
    assert {item["name"] for item in default_items} == {"coding-agent-system", "skill-a"}
    other_items = client.get("/api/prompts", params={"workspace_id": "ws_other"}).json()["items"]
    assert [item["id"] for item in other_items] == [other_workspace["id"]]
    skill_items = client.get("/api/prompts", params={"asset_type": "skill"}).json()["items"]
    assert [item["id"] for item in skill_items] == [skill["id"]]
    assert client.get("/api/prompts", params={"asset_type": "bogus"}).status_code == 422
    assert client.get("/api/prompts", params={"status": "bogus"}).status_code == 422

    detail = client.get(f"/api/prompts/{data['id']}").json()
    assert detail["version_count"] == 0
    assert detail["versions"] == []
    assert client.get(f"/api/prompts/{data['id']}", params={"workspace_id": "ws_other"}).status_code == 404
    assert client.get("/api/prompts/prm_missing").status_code == 404

    # Sub-resources are workspace-scoped too: other-workspace assets require an explicit workspace.
    assert _create_version(client, other_workspace["id"], {"content": "locked"}).status_code == 404
    allowed = client.post(
        f"/api/prompts/{other_workspace['id']}/versions",
        params={"workspace_id": "ws_other"},
        json={"content": "allowed"},
    )
    assert allowed.status_code == 201

    invalid_name = client.post("/api/prompts", json={"name": "bad name!"})
    assert invalid_name.status_code == 422
    invalid_type = client.post("/api/prompts", json={"name": "valid-name", "asset_type": "evaluator"})
    assert invalid_type.status_code == 422


def test_prompt_versions_content_hash_and_numbering(client: TestClient):
    asset = _create_asset(client, "coding-agent-system", asset_type="prompt")
    content_v1 = "You are {{role}}. Reply to {{ user }} in {{style}}."
    first = _create_version(client, asset["id"], {"content": content_v1, "created_by": "alice"})
    assert first.status_code == 201, first.text
    v1 = first.json()["version"]
    assert v1["version"] == "v1"
    assert v1["token_count"] == (len(content_v1) + 3) // 4
    assert v1["package_manifest"] == []
    assert v1["package_ref"] is None
    assert v1["trigger_keywords"] == []

    second = _create_version(
        client,
        asset["id"],
        {"content": "You are {{role}}. Reply concisely.", "change_note": "shorten"},
    )
    assert second.status_code == 201
    v2 = second.json()["version"]
    assert v2["version"] == "v2"
    assert v2["content_hash"] != v1["content_hash"]
    assert v2["change_note"] == "shorten"
    assert second.json()["asset"]["active_version_id"] == v1["id"]

    versions = client.get(f"/api/prompts/{asset['id']}").json()["versions"]
    assert [item["version"] for item in versions] == ["v1", "v2"]

    # Skill metadata and package manifest both feed into content_hash; omitted trigger fields inherit.
    skill = _create_asset(client, "skill-hash")
    skill_v1 = _create_version(
        client,
        skill["id"],
        {
            "content": "Same body",
            "trigger_description": "alpha",
            "trigger_keywords": ["k"],
            "declared_tools": ["t"],
        },
    ).json()["version"]
    skill_v2 = _create_version(client, skill["id"], {"content": "Same body", "trigger_description": "beta"}).json()[
        "version"
    ]
    skill_v3 = _create_version(client, skill["id"], {"content": "Same body"}).json()["version"]
    assert skill_v1["package_ref"] == skill_v2["package_ref"] == skill_v3["package_ref"]
    assert skill_v1["content_hash"] != skill_v2["content_hash"]
    assert skill_v2["trigger_description"] == "beta"
    assert skill_v2["trigger_keywords"] == ["k"]
    assert skill_v2["declared_tools"] == ["t"]
    assert skill_v3["trigger_description"] == "beta"
    assert skill_v3["content_hash"] == skill_v2["content_hash"]


def test_diff_endpoint_reports_content_files_binary_and_metadata(client: TestClient):
    asset = _create_asset(client, "skill-diff")
    binary_v1 = b"\x00\x01old-binary"
    binary_v2 = b"\x00\x02new-binary"
    skill_v1 = "# Triage\nStep one.\n"
    skill_v2 = "# Triage\nStep one.\nStep two.\n"
    v1 = _create_version(
        client,
        asset["id"],
        {
            "trigger_description": "old trigger",
            "package_files": [
                {"path": "SKILL.md", "content": skill_v1},
                {"path": "scripts/run.py", "content": "print('run')\n"},
                {"path": "docs/old.md", "content": "legacy doc\n"},
                {"path": "assets/logo.bin", "content_base64": _b64(binary_v1)},
            ],
        },
    ).json()["version"]
    v2 = _create_version(
        client,
        asset["id"],
        {
            "trigger_description": "new trigger",
            "declared_tools": ["load_skill"],
            "package_files": [
                {"path": "SKILL.md", "content": skill_v2},
                {"path": "scripts/run.py", "content": "print('run')\n"},
                {"path": "docs/new.md", "content": "fresh doc\n"},
                {"path": "assets/logo.bin", "content_base64": _b64(binary_v2)},
                {"path": "assets/data.bin", "content_base64": _b64(b"\x00new-data")},
            ],
        },
    ).json()["version"]
    assert v1["version"] == "v1" and v2["version"] == "v2"

    diff_response = client.get(f"/api/prompts/{asset['id']}/diff", params={"from_version": "v1", "to_version": "v2"})
    assert diff_response.status_code == 200, diff_response.text
    diff = diff_response.json()
    assert diff["token_count_delta"] == v2["token_count"] - v1["token_count"]
    assert diff["content_changed"] is True
    assert diff["content_diff"]["lines_added"] >= 1
    assert any(line.startswith("+") and "Step two." in line for line in diff["content_diff"]["unified"])

    summary = diff["summary"]
    assert summary["added"] == 2
    assert summary["removed"] == 1
    assert summary["modified"] == 2
    assert summary["unchanged"] == 1
    assert summary["total"] == 6

    files = {entry["path"]: entry for entry in diff["files"]}
    assert set(files) == {"SKILL.md", "docs/old.md", "docs/new.md", "assets/logo.bin", "assets/data.bin"}
    skill_entry = files["SKILL.md"]
    assert skill_entry["status"] == "modified"
    assert skill_entry["binary"] is False
    assert skill_entry["lines_added"] >= 1
    assert any(line.startswith("+") and "Step two." in line for line in skill_entry["unified"])
    removed_doc = files["docs/old.md"]
    assert removed_doc["status"] == "removed"
    assert removed_doc["new_sha256"] is None
    assert any(line.startswith("-") and "legacy doc" in line for line in removed_doc["unified"])
    added_doc = files["docs/new.md"]
    assert added_doc["status"] == "added"
    assert added_doc["old_sha256"] is None
    logo = files["assets/logo.bin"]
    assert logo["status"] == "modified"
    assert logo["binary"] is True
    assert logo["unified"] == []
    assert logo["old_sha256"] != logo["new_sha256"]
    assert files["assets/data.bin"]["status"] == "added"
    assert files["assets/data.bin"]["binary"] is True

    metadata = {item["field"]: item for item in diff["metadata_changes"]}
    assert metadata["trigger_description"]["from"] == "old trigger"
    assert metadata["trigger_description"]["to"] == "new trigger"
    assert metadata["declared_tools"]["from"] == []
    assert metadata["declared_tools"]["to"] == ["load_skill"]

    # Defaults compare the latest two versions; explicit bounds are validated.
    default_diff = client.get(f"/api/prompts/{asset['id']}/diff").json()
    assert default_diff["from"]["version"] == "v1"
    assert default_diff["to"]["version"] == "v2"
    reversed_diff = client.get(
        f"/api/prompts/{asset['id']}/diff", params={"from_version": "v2", "to_version": "v1"}
    ).json()
    assert reversed_diff["summary"]["added"] == 1
    assert reversed_diff["summary"]["removed"] == 2
    assert client.get(f"/api/prompts/{asset['id']}/diff", params={"from_version": "v9"}).status_code == 404
    assert (
        client.get(f"/api/prompts/{asset['id']}/diff", params={"from_version": "v1", "to_version": "v1"}).status_code
        == 422
    )

    prompt = _create_asset(client, "prompt-diff", asset_type="prompt")
    _create_version(client, prompt["id"], {"content": "line one\n"})
    _create_version(client, prompt["id"], {"content": "line one\nline two\n"})
    prompt_diff = client.get(f"/api/prompts/{prompt['id']}/diff").json()
    assert prompt_diff["files"] == []
    assert prompt_diff["summary"]["total"] == 0
    assert any(line.startswith("+") and "line two" in line for line in prompt_diff["content_diff"]["unified"])

    single = _create_asset(client, "prompt-single", asset_type="prompt")
    _create_version(client, single["id"], {"content": "only version"})
    assert client.get(f"/api/prompts/{single['id']}/diff").status_code == 422


def test_historical_version_package_stays_retrievable(client: TestClient):
    asset = _create_asset(client, "skill-history")
    _create_version(client, asset["id"], {"content": "version one body"})
    _create_version(
        client,
        asset["id"],
        {
            "content": "version two body",
            "package_files": [
                {"path": "SKILL.md", "content": "version two body"},
                {"path": "extra.txt", "content": "extra"},
            ],
        },
    )
    old = client.get(f"/api/prompts/{asset['id']}/versions/v1/package")
    assert old.status_code == 200
    assert old.json()["files"][0]["text"] == "version one body"
    new = client.get(f"/api/prompts/{asset['id']}/versions/v2/package")
    assert new.status_code == 200
    assert {entry["path"] for entry in new.json()["files"]} == {"SKILL.md", "extra.txt"}
    by_id = client.get(f"/api/prompts/{asset['id']}/versions/{old.json()['version_id']}/package")
    assert by_id.status_code == 200


def test_concurrent_version_allocation(client: TestClient):
    asset = _create_asset(client, "prompt-concurrent", asset_type="prompt")
    app = client.app
    settings: Settings = app.state.settings
    factory = app.state.session_factory

    def allocate(index: int) -> tuple[str, str]:
        with factory() as db:
            row = create_prompt_version(
                db,
                settings,
                asset["id"],
                PromptVersionCreate(content=f"concurrent body {index}", change_note=f"thread-{index}"),
            )
            return row.version, row.id

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(allocate, range(6)))
    labels = sorted(label for label, _ in results)
    assert labels == [f"v{number}" for number in range(1, 7)]
    assert len({row_id for _, row_id in results}) == 6
    with factory() as db:
        rows = list(db.scalars(select(PromptVersion).where(PromptVersion.asset_id == asset["id"])))
        assert len(rows) == 6
        assert len({row.version for row in rows}) == 6


def test_asset_usage_dedupe_and_ownership(client: TestClient):
    skill_a = _create_asset(client, "skill-usage-a")
    skill_b = _create_asset(client, "skill-usage-b")
    version_a = _create_version(client, skill_a["id"], {"content": "A body"}).json()["version"]
    version_b = _create_version(client, skill_b["id"], {"content": "B body"}).json()["version"]
    factory = client.app.state.session_factory

    with factory() as db:
        first, created = record_asset_usage(
            db,
            asset_id=skill_a["id"],
            version_id=version_a["id"],
            source_event_type="trace",
            source_event_id="trc_1",
            usage_kind="injected",
            trace_id="trc_1",
            session_id="ses_1",
            token_overhead=120,
        )
        db.commit()
        assert created is True
        replay, created = record_asset_usage(
            db,
            asset_id=skill_a["id"],
            version_id=version_a["id"],
            source_event_type="trace",
            source_event_id="trc_1",
            usage_kind="injected",
            trace_id="trc_1",
            session_id="ses_1",
            token_overhead=120,
        )
        db.commit()
        assert created is False
        assert replay.id == first.id
        assert first.token_overhead == 120

        loaded, created = record_asset_usage(
            db,
            asset_id=skill_a["id"],
            version_id=version_a["id"],
            source_event_type="trace",
            source_event_id="trc_1",
            usage_kind="loaded",
            trace_id="trc_1",
        )
        db.commit()
        assert created is True and loaded.id != first.id

        row_a, created_a = record_asset_usage(
            db,
            asset_id=skill_a["id"],
            version_id=version_a["id"],
            source_event_type="tool_call",
            source_event_id="call_1",
            tool_call_id="call_1",
            task_id="task_1",
        )
        row_b, created_b = record_asset_usage(
            db,
            asset_id=skill_b["id"],
            version_id=version_b["id"],
            source_event_type="tool_call",
            source_event_id="call_1",
            tool_call_id="call_1",
            task_id="task_1",
        )
        db.commit()
        assert created_a and created_b
        assert row_a.id != row_b.id
        assert row_a.task_id == "task_1" and row_b.tool_call_id == "call_1"
        assert db.scalar(select(func.count()).select_from(AssetUsage)) == 4

        with pytest.raises(PromptValidationError, match="does not belong to the referenced asset"):
            record_asset_usage(
                db,
                asset_id=skill_a["id"],
                version_id=version_b["id"],
                source_event_type="trace",
                source_event_id="trc_2",
            )
        with pytest.raises(PromptValidationError, match="usage_kind"):
            record_asset_usage(
                db,
                asset_id=skill_a["id"],
                version_id=version_a["id"],
                source_event_type="trace",
                source_event_id="trc_3",
                usage_kind="bogus",
            )
        with pytest.raises(PromptValidationError, match="workspace"):
            record_asset_usage(
                db,
                asset_id=skill_a["id"],
                version_id=version_a["id"],
                source_event_type="trace",
                source_event_id="trc_4",
                workspace_id="ws_other",
            )
        with pytest.raises(PromptValidationError, match="source_event_type"):
            record_asset_usage(
                db,
                asset_id=skill_a["id"],
                version_id=version_a["id"],
                source_event_type="",
                source_event_id="trc_5",
            )


def test_eval_trial_results_unique_per_trial(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    factory = app.state.session_factory
    with factory() as db:
        dataset = db.scalar(select(EvalDataset))
        provider = db.scalar(select(Provider))
        run = EvalRun(
            id="run_trial_test",
            dataset_id=dataset.id,
            provider_id=provider.id,
            model="mock-orion-large",
        )
        db.add(run)
        db.commit()
        db.add(EvalTrialResult(id="etr_1", run_id=run.id, case_id="q-01", trial_index=1))
        db.commit()
        db.add(EvalTrialResult(id="etr_2", run_id=run.id, case_id="q-01", trial_index=1))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(EvalTrialResult(id="etr_3", run_id=run.id, case_id="q-01", trial_index=2))
        db.commit()
        assert db.scalar(select(func.count()).select_from(EvalTrialResult)) == 2


_ADDITIVE_COLUMNS = {
    "traces": [
        "prompt_asset_id",
        "prompt_name",
        "prompt_version_id",
        "prompt_version",
        "prompt_variant",
        "skills_loaded",
        "skill_token_overhead",
    ],
    "tool_decisions": ["task_id"],
    "tool_executions": ["task_id"],
    "audit_events": ["trace_id", "call_id", "task_id"],
    "eval_runs": [
        "experiment_id",
        "arm",
        "prompt_asset_id",
        "prompt_version_id",
        "skill_mode",
        "experiment_snapshot",
    ],
}
_ADDITIVE_INDEXES = {
    "traces": ["ix_traces_prompt_asset_id", "ix_traces_prompt_version_id"],
    "tool_decisions": ["ix_tool_decisions_task_id"],
    "tool_executions": ["ix_tool_executions_task_id"],
    "audit_events": ["ix_audit_events_trace_id", "ix_audit_events_call_id", "ix_audit_events_task_id"],
    "eval_runs": ["ix_eval_runs_experiment_id"],
}


def test_additive_migration_restores_columns_indexes_and_legacy_rows(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in _ADDITIVE_COLUMNS:
            for index in inspector.get_indexes(table):
                conn.execute(text(f'DROP INDEX IF EXISTS "{index["name"]}"'))
            for column in _ADDITIVE_COLUMNS[table]:
                conn.execute(text(f'ALTER TABLE "{table}" DROP COLUMN "{column}"'))
        conn.execute(
            text(
                "INSERT INTO traces (id, workspace_id, requested_model, model, endpoint, source, status, "
                "streamed, prompt_tokens, completion_tokens, total_tokens, tokens_estimated, cost_usd, "
                "tool_call_count, request_json, metadata_json, created_at) VALUES ('trc_legacy', 'ws_default', "
                "'mock-orion-large', 'mock-orion-large', '/v1/chat/completions', 'gateway', 'success', 0, "
                "1, 1, 2, 0, 0.0, 0, '{}', '{}', CURRENT_TIMESTAMP)"
            )
        )

    inspector = inspect(engine)
    assert "prompt_asset_id" not in {column["name"] for column in inspector.get_columns("traces")}

    added = ensure_schema_columns(engine)
    expected_columns = {f"{table}.{column}" for table, columns in _ADDITIVE_COLUMNS.items() for column in columns}
    assert expected_columns <= set(added)
    assert ensure_schema_columns(engine) == []

    created_indexes = ensure_schema_indexes(engine)
    inspector = inspect(engine)
    for table, names in _ADDITIVE_INDEXES.items():
        existing = {row["name"] for row in inspector.get_indexes(table)}
        assert set(names) <= existing
        assert {f"{table}.{name}" for name in names} <= set(created_indexes)
    assert "ix_traces_created_status" in {row["name"] for row in inspector.get_indexes("traces")}
    assert ensure_schema_indexes(engine) == []

    with engine.connect() as conn:
        legacy = conn.execute(
            text("SELECT prompt_asset_id, skills_loaded, skill_token_overhead FROM traces WHERE id = 'trc_legacy'")
        ).one()
    assert legacy[0] is None
    assert legacy[1] is None
    assert legacy[2] == 0

    Session = sessionmaker(bind=engine)
    with Session() as session:
        trace = session.get(Trace, "trc_legacy")
        detail = trace_detail(trace)
        assert detail["prompt_asset_id"] is None
        assert detail["skills_loaded"] == []
        assert detail["skill_token_overhead"] == 0
        assert detail["status"] == "success"

    tables = set(inspect(engine).get_table_names())
    assert {"prompt_assets", "prompt_versions", "asset_usage", "eval_trial_results"} <= tables


def _tool_schema(name: str, description: str = "Look up the weather.", properties: dict | None = None) -> dict:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties or {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    }


def test_tool_schema_asset_versions_validation_and_diff(client: TestClient):
    # A tool asset is created under the same immutable-version governance as prompts and skills.
    created = client.post(
        "/api/prompts",
        json={"name": "get_weather", "asset_type": "tool", "description": "weather lookup tool"},
        headers=_auth(client),
    )
    assert created.status_code == 201, created.text
    asset = created.json()
    assert asset["asset_type"] == "tool"

    listed = client.get("/api/prompts", params={"asset_type": "tool"}).json()["items"]
    assert [item["id"] for item in listed] == [asset["id"]]
    prompt_list = client.get("/api/prompts", params={"asset_type": "prompt"}).json()["items"]
    assert asset["id"] not in {item["id"] for item in prompt_list}

    # Tool versions require a schema (not free-form content).
    missing = _create_version(client, asset["id"], {"content": "just text"})
    assert missing.status_code == 422
    assert "tool_schema" in missing.json()["detail"]

    v1 = _create_version(client, asset["id"], {"tool_schema": _tool_schema("get_weather")})
    assert v1.status_code == 201, v1.text
    v1_body = v1.json()["version"]
    assert v1_body["version"] == "v1"
    assert v1_body["tool_schema"]["name"] == "get_weather"
    assert v1_body["content"] == "Look up the weather."
    assert v1_body["package_ref"] is None

    # The schema name must match the asset name; parameters must be a usable object schema.
    wrong_name = _create_version(client, asset["id"], {"tool_schema": _tool_schema("other_tool")})
    assert wrong_name.status_code == 422
    bad_type = _create_version(
        client,
        asset["id"],
        {"tool_schema": {"name": "get_weather", "description": "x", "parameters": {"type": "string"}}},
    )
    assert bad_type.status_code == 422
    no_props = _create_version(
        client,
        asset["id"],
        {"tool_schema": {"name": "get_weather", "description": "x", "parameters": {"type": "object"}}},
    )
    assert no_props.status_code == 422
    unknown_required = _create_version(
        client,
        asset["id"],
        {
            "tool_schema": {
                "name": "get_weather",
                "description": "x",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["country"],
                },
            }
        },
    )
    assert unknown_required.status_code == 422
    bad_prop_type = _create_version(
        client,
        asset["id"],
        {
            "tool_schema": {
                "name": "get_weather",
                "description": "x",
                "parameters": {"type": "object", "properties": {"city": {"type": "datetime"}}},
            }
        },
    )
    assert bad_prop_type.status_code == 422

    # A prompt version cannot smuggle a tool schema; a tool version cannot smuggle package files.
    prompt_asset = _create_asset(client, "prompt-no-schema", asset_type="prompt")
    smuggled = _create_version(
        client,
        prompt_asset["id"],
        {"content": "hello", "tool_schema": _tool_schema("get_weather")},
    )
    assert smuggled.status_code == 422
    package = _create_version(
        client,
        asset["id"],
        {"tool_schema": _tool_schema("get_weather"), "package_files": [{"path": "SKILL.md", "content": "x"}]},
    )
    assert package.status_code == 422

    # v2 changes only the description: hash changes, schema diff is reported.
    v2 = _create_version(
        client,
        asset["id"],
        {"tool_schema": _tool_schema("get_weather", description="Weather lookup by city.")},
    )
    assert v2.status_code == 201, v2.text
    v2_body = v2.json()["version"]
    assert v2_body["version"] == "v2"
    assert v2_body["content_hash"] != v1_body["content_hash"]

    diff = client.get(f"/api/prompts/{asset['id']}/diff", params={"from_version": "v1", "to_version": "v2"})
    assert diff.status_code == 200, diff.text
    payload = diff.json()
    assert payload["tool_schema_changed"] is True
    assert payload["content_changed"] is True
    assert any(change["field"] == "tool_schema" for change in payload["metadata_changes"])

    same_hash = _create_version(
        client,
        asset["id"],
        {"tool_schema": _tool_schema("get_weather", description="Weather lookup by city.")},
    )
    assert same_hash.status_code == 201
    assert same_hash.json()["version"]["content_hash"] == v2_body["content_hash"]


def test_tool_schema_resolution_pins_versions_and_records_trace_summary(tmp_path: Path):
    from app.services.tool_schema_service import resolve_tool_definitions

    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset = client.post(
            "/api/prompts",
            json={"name": "get_weather", "asset_type": "tool", "description": "weather tool"},
            headers=_auth(client),
        ).json()
        v1 = _create_version(
            client,
            asset["id"],
            {"tool_schema": _tool_schema("get_weather", description="v1 description")},
        ).json()["version"]
        v2 = _create_version(
            client,
            asset["id"],
            {
                "tool_schema": _tool_schema(
                    "get_weather",
                    description="v2 description",
                    properties={"city": {"type": "string"}, "unit": {"type": "string", "enum": ["c", "f"]}},
                )
            },
        ).json()["version"]
        # v1 was auto-activated as the first version; record v2 explicitly for clarity.
        assert v2["version"] == "v2"

        with app.state.session_factory() as db:
            latest_defs, summary = resolve_tool_definitions(
                db, workspace_id="ws_default", allowed_tools=["get_weather"]
            )
            assert summary["resolved"][0]["version"] == "v2"
            assert latest_defs[0]["function"]["description"] == "v2 description"
            assert summary["tools_hash"]

            pinned_defs, pinned_summary = resolve_tool_definitions(
                db,
                workspace_id="ws_default",
                allowed_tools=["get_weather"],
                tool_schema_refs={"get_weather": "v1"},
            )
            assert pinned_summary["resolved"][0]["version_id"] == v1["id"]
            assert pinned_defs[0]["function"]["description"] == "v1 description"
            assert pinned_summary["tools_hash"] != summary["tools_hash"]

            by_id_defs, by_id_summary = resolve_tool_definitions(
                db,
                workspace_id="ws_default",
                allowed_tools=["get_weather"],
                tool_schema_refs={"get_weather": v1["id"]},
            )
            assert by_id_summary["resolved"][0]["version"] == "v1"
            assert by_id_defs[0]["function"]["parameters"]["properties"] == {
                "city": {"type": "string", "description": "City name"}
            }

            # Missing tool assets fall back to builtin schemas; unknown explicit refs are reported.
            builtin_defs, builtin_summary = resolve_tool_definitions(
                db,
                workspace_id="ws_default",
                allowed_tools=["get_weather", "read_file", "unknown_tool"],
            )
            assert builtin_summary["builtin_fallback"] == ["read_file", "unknown_tool"]
            assert len(builtin_defs) == 3
            assert {item["function"]["name"] for item in builtin_defs} == {"get_weather", "read_file", "unknown_tool"}

            bad_ref_defs, bad_ref_summary = resolve_tool_definitions(
                db,
                workspace_id="ws_default",
                allowed_tools=["get_weather"],
                tool_schema_refs={"get_weather": "v99"},
            )
            assert bad_ref_summary["missing_refs"] == [{"name": "get_weather", "ref": "v99"}]
            assert bad_ref_summary["builtin_fallback"] == ["get_weather"]
            assert bad_ref_defs[0]["function"]["description"] == "Get weather for a city."

        # Gateway traces record what tools array the model actually saw.
        response = client.post(
            "/v1/chat/completions",
            headers={**_auth(client), "X-ModelGuard-Session": "ses_tools_summary"},
            json={
                "model": "mock-orion-large",
                "messages": [{"role": "user", "content": "hello"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "lookup_order",
                            "description": "Look up an order",
                            "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
                        },
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        trace_id = response.headers["X-ModelGuard-Trace-Id"]
        detail = client.get(f"/api/traces/{trace_id}").json()["trace"]
        assert detail["tools_count"] == 1
        assert detail["tool_names"] == ["lookup_order"]
        assert len(detail["tools_hash"]) == 64

        no_tools = client.post(
            "/v1/chat/completions",
            headers={**_auth(client), "X-ModelGuard-Session": "ses_no_tools"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert no_tools.status_code == 200
        empty_detail = client.get(f"/api/traces/{no_tools.headers['X-ModelGuard-Trace-Id']}").json()["trace"]
        assert empty_detail["tools_count"] == 0
        assert empty_detail["tool_names"] == []
        assert empty_detail["tools_hash"] is None
