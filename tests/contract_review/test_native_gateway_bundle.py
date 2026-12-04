from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import verify_gateway_adapter_bundle as bundle


def test_windows_electron_packages_the_explicit_local_gateway_after_locked_sync():
    source = (Path(__file__).resolve().parents[2] / "scripts/build-electron-exe.ps1").read_text(encoding="utf-8-sig")
    assert "[string]$GatewayWheelPath" in source
    assert '"-GatewayWheelPath requires -Test and a fresh backend."' in source
    sync_call = "uv sync --locked --extra dev --extra cua"
    assert source.count(sync_call) == 1
    sync = source.index(sync_call)
    override = source.index("uv pip install", sync)
    freeze = source.index("uv run --no-sync pyinstaller", override)
    verify = source.index("verify_gateway_adapter_bundle.py", freeze)
    assert sync < override < freeze < verify
    assert "--no-deps" in source[override:freeze]
    assert "--require-native-contract-review" in source[verify:]
    assert "UV_PROJECT_ENVIRONMENT" in source
    assert "$env:JIUWENSWARM_DATA_DIR = $GatewayWheelBuildData" in source
    assert "$env:JIUWENSWARM_HOME = $GatewayWheelBuildData" in source
    assert '$env:JIUWENSWARM_DATA_LAYOUT = "legacy"' in source
    assert source.index("$env:JIUWENSWARM_DATA_DIR = $GatewayWheelBuildData") < freeze
    assert source.index('$env:UV_PYTHON = "3.11"') < sync
    assert "$env:UV_PYTHON = $PreviousUvPython" in source

    assert 'Join-Path $ProjectRoot "build\\native-gateway-wheel-venv"' in source
    assert 'Join-Path $ProjectRoot "dist\\native-gateway-wheel-test"' in source
    assert '$BackendDist = Join-Path $DistributionRoot $BuildDistDirName' in source
    assert '$ElectronAppDir = Join-Path $DistributionRoot "$BuildDisplayName-Electron"' in source
    assert 'Join-Path (Split-Path -Parent $VenvPython) "uv.exe"' in source
    assert "/DElectronDistSubdir=" in source
    inno = (Path(__file__).resolve().parents[2] / "scripts/installer-electron.iss").read_text(encoding="utf-8-sig")
    assert '#define ElectronDistSubdir "dist"' in inno
    assert r"OutputDir={#ProjectRoot}\{#ElectronDistSubdir}" in inno
    assert r'{#ElectronDistSubdir}\{#MyAppName}-Electron\*' in inno


def test_gateway_bundle_probes_native_routes_without_a_logged_in_peer(monkeypatch):
    seen = set()

    async def dispatch(channel, *, method, outbound, request_id, session_id, user_message, params):
        seen.add(method)
        assert isinstance(session_id, str) and session_id
        assert user_message.metadata == {}
        assert not getattr(outbound, "verified_user_id", None)
        await channel.send_response(outbound, request_id, ok=False, code="FORBIDDEN")

    monkeypatch.setattr(bundle, "import_module", lambda name: SimpleNamespace(dispatch_web_request=dispatch))
    bundle.verify_native_contract_review_gateway()

    assert {
        "contract_review.upload", "contract_review.snapshot", "contract_review.confirm",
        "contract_review.refresh", "contract_review.graph", "contract_review.retry",
        "contract_review.opinion_conflicts", "contract_review.resolve_opinion",
    } <= seen


def test_gateway_bundle_rejects_a_frozen_gateway_missing_a_native_route(monkeypatch):
    async def dispatch(channel, *, method, outbound, request_id, session_id, user_message, params):
        code = "METHOD_NOT_FOUND" if method == "contract_review.refresh" else "FORBIDDEN"
        await channel.send_response(outbound, request_id, ok=False, code=code)

    monkeypatch.setattr(bundle, "import_module", lambda name: SimpleNamespace(dispatch_web_request=dispatch))
    with pytest.raises(RuntimeError, match=r"contract_review\.refresh"):
        bundle.verify_native_contract_review_gateway()


@pytest.mark.parametrize("missing", [
    "jiuwenswarm.gateway.channel_manager.web.speech_handlers",
    "jiuwenswarm.common.service_errors",
    "jiuwenswarm.extensions_v2.webui.adapter",
])
def test_gateway_bundle_rejects_missing_dependencies_of_file_loaded_plugins(monkeypatch, missing):
    def import_frozen(name):
        if name == missing:
            raise ModuleNotFoundError(f"No module named '{name}'", name=name)
        return SimpleNamespace(__all__=())

    monkeypatch.setattr(bundle.sys, "frozen", True, raising=False)
    monkeypatch.setattr(bundle, "import_module", import_frozen)
    monkeypatch.setattr(bundle, "verify_gateway_extensions", lambda: None)

    with pytest.raises(ModuleNotFoundError) as error:
        bundle.verify_gateway_adapter_bundle()
    assert error.value.name == missing


def test_gateway_freeze_collects_dependencies_of_file_loaded_plugins():
    spec = (Path(__file__).resolve().parents[2] / "scripts/jiuwenswarm.spec").read_text(encoding="utf-8-sig")
    assert '"jiuwenswarm.gateway.channel_manager.web.speech_handlers"' in spec
    assert '"jiuwenswarm.common.service_errors"' in spec
    assert '"jiuwenswarm.extensions_v2.webui.adapter"' in spec


@pytest.mark.parametrize("required", [False, True])
def test_gateway_bundle_passes_the_probe_to_the_isolated_child_only(monkeypatch, tmp_path, required):
    observed = {}
    flag = "JIUWENSWARM_VERIFY_NATIVE_CONTRACT_REVIEW"

    def run(args, *, env, **kwargs):
        observed.update(env)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bundle, "find_spec", lambda _: SimpleNamespace(submodule_search_locations=[str(tmp_path)]))
    monkeypatch.setattr(bundle.subprocess, "run", run)
    monkeypatch.setenv(flag, "parent-value")
    monkeypatch.setenv("JIUWENSWARM_DATA_LAYOUT", "profile")
    assert bundle.run_isolated(tmp_path / "workswarm.exe", require_native_contract_review=required) == 0
    assert (observed.get(flag) == "1") == required
    assert observed["JIUWENSWARM_DATA_DIR"] != str(tmp_path)
    assert observed["JIUWENSWARM_DATA_LAYOUT"] == ("legacy" if required else "profile")
    assert bundle.os.environ[flag] == "parent-value"
    assert bundle.os.environ["JIUWENSWARM_DATA_LAYOUT"] == "profile"
