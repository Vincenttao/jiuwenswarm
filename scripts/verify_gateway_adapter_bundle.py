# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify Gateway imports, native routes and extension resources in the frozen backend."""

import argparse
import asyncio
import inspect
import logging
import os
import sys
import subprocess
from importlib import import_module
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any


_EXTENSION_FILES = ("extension.yaml", "extension.py")
_LEGACY_ADX_REQUIRED_ENV = "JIUWENSWARM_VERIFY_LEGACY_ADX"
_NATIVE_CONTRACT_REVIEW_ENV = "JIUWENSWARM_VERIFY_NATIVE_CONTRACT_REVIEW"
_NATIVE_CONTRACT_REVIEW_METHODS = (
    "contract_review.upload",
    "contract_review.snapshot",
    "contract_review.confirm",
    "contract_review.refresh",
    "contract_review.graph",
    "contract_review.retry",
    "contract_review.opinion_conflicts",
    "contract_review.resolve_opinion",
)
_EXPECTED_REFUSAL_CODE = "FORBIDDEN"


def verify_gateway_extensions() -> None:
    """Exercise the package's file-based loader without starting extensions."""
    package = import_module("agent_gateway")
    import_module("agent_gateway.app_gateway")
    version("agent-gateway")
    extension_loader = import_module("agent_gateway.extensions.loader").ExtensionLoader

    class VerificationLoader(extension_loader):
        """Expose import-only verification without registering or starting plugins."""

        @classmethod
        def import_entry(cls, root: Path):
            return cls._import_module(root)

    loader = VerificationLoader
    extension_dir = Path(package.__file__).resolve().parent / "extensions"
    # The launcher detects legacy ADX in the installed dependency before examining the bundle.
    expected_extensions = ["agentos", "runtime_management_extension"]
    if os.environ.get(_LEGACY_ADX_REQUIRED_ENV) == "1":
        expected_extensions.append("adx")
    for name in expected_extensions:
        root = extension_dir / name
        for filename in _EXTENSION_FILES:
            if not (root / filename).is_file():
                raise RuntimeError(f"Missing frozen Gateway extension resource: {root / filename}")
        if not loader.load_manifest(root):
            raise RuntimeError(f"Empty frozen Gateway extension manifest: {root}")
        module = loader.import_entry(root)
        if not callable(getattr(module, "register_extensions", None)):
            raise RuntimeError(f"Missing Gateway extension registration entry: {root}")


def verify_gateway_adapter_bundle() -> None:
    """Fail if a lazy adapter implementation or its imports was not frozen."""
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Gateway adapter verification must run inside the frozen executable")
    gateway_adapter = import_module("jiuwenswarm.server.runtime.gateway_adapter")
    for export_name in gateway_adapter.__all__:
        getattr(gateway_adapter, export_name)
    # The Front port can be ready before this lazy backend import succeeds.
    for module_name in (
        "jiuwenswarm.server.agent_ws_server",
        "agent_gateway.app_gateway",
        "agent_gateway.channel_manager.im_platforms.welink.welink_runtime",
        "openjiuwen.harness.persistent_agent",
        "openjiuwen_runtime.foundation.security.link_mtls_config",
        "jiuwenswarm.server.jiuwenmate.agent_mail_local_provider",
        "jiuwenswarm.server.jiuwenmate.dingtalk_cli_local_provider",
        "jiuwenswarm.gateway.channel_manager.web.rea_setup_handlers",
    ):
        import_module(module_name)
    verify_gateway_extensions()


class _ProbeChannel:
    """Minimal web channel: no registered handlers, no local-only methods, no identity."""

    def __init__(self) -> None:
        # Empty tables keep route resolution inside the frozen Gateway itself.
        self._method_handlers: dict[str, Any] = {}
        self._local_only_methods: set[str] = set()
        self.responses: list[tuple[bool, str | None]] = []

    async def send_response(
        self,
        outbound: Any,
        request_id: str,
        *,
        ok: bool,
        code: str | None = None,
        **_kwargs: Any,
    ) -> None:
        del outbound, request_id
        self.responses.append((bool(ok), code))


def _probe_dispatch_kwargs(
    dispatch_web_request: Any,
    *,
    method: str,
    outbound: Any,
    request_id: str,
    params: dict[str, Any],
    session: Any,
    request: Any,
) -> dict[str, Any]:
    """Mirror the installed Gateway's dispatch signature instead of guessing it."""
    try:
        parameters = inspect.signature(dispatch_web_request).parameters
    except (TypeError, ValueError):
        return {"method": method, "outbound": outbound, "request_id": request_id, "params": params}
    values: dict[str, Any] = {
        "method": method,
        "outbound": outbound,
        "request_id": request_id,
        "params": params,
        "user_message": outbound.user_message,
        "session": session,
        "request": request,
    }
    # Older or newer Gateway builds may name the payload bag "payload".
    if "params" not in parameters and "payload" in parameters:
        values["payload"] = params
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return values
    return {name: value for name, value in values.items() if name in parameters}


async def _probe_native_contract_review_routes(dispatch_web_request: Any) -> None:
    """Dispatch every native contract-review route without credentials or network."""
    for method in _NATIVE_CONTRACT_REVIEW_METHODS:
        request_id = f"contract-review-probe-{method}"
        params: dict[str, Any] = {}
        channel = _ProbeChannel()
        # No verified identity and empty message metadata: dispatch must recognise
        # the native route and refuse it before any handler, model or MCP runs.
        outbound = SimpleNamespace(user_message=SimpleNamespace(metadata={}))
        session = SimpleNamespace(session_id=request_id, user_id=None)
        request = SimpleNamespace(method=method, request_id=request_id, params=params)
        kwargs = _probe_dispatch_kwargs(
            dispatch_web_request,
            method=method,
            outbound=outbound,
            request_id=request_id,
            params=params,
            session=session,
            request=request,
        )
        try:
            await dispatch_web_request(channel, **kwargs)
        except RuntimeError as exc:
            # A frozen Gateway that lost the route raises instead of refusing.
            raise RuntimeError(
                f"Frozen Gateway is missing native contract-review route {method!r}: {exc}"
            ) from exc
        if not channel.responses:
            raise RuntimeError(f"Native contract-review route {method!r} answered without dispatch")
        ok, code = channel.responses[-1]
        if ok:
            raise RuntimeError(f"Native contract-review route {method!r} served an anonymous request")
        if code != _EXPECTED_REFUSAL_CODE:
            raise RuntimeError(
                f"Frozen Gateway does not recognise native route {method!r} (code={code!r})"
            )


def verify_native_contract_review_gateway() -> None:
    """Prove the frozen Gateway still routes every native contract-review operation."""
    dispatch_web_request = import_module("agent_gateway.channel_manager.web.invoke").dispatch_web_request
    asyncio.run(_probe_native_contract_review_routes(dispatch_web_request))


def run_isolated(executable: Path, *, require_native_contract_review: bool = False) -> int:
    """Set paths before the frozen entrypoint can import or cache user settings."""
    # 仅转绝对路径，不解析软链：源码仓验证时 executable 是 .venv/bin/python
    # 软链，resolve() 会换成基座解释器，丢失 venv site-packages（editable
    # 安装的 agent_gateway / jiuwenswarm 将无法导入）。
    executable = Path(os.path.abspath(executable))
    script = Path(__file__).resolve()
    gateway_spec = find_spec("agent_gateway")
    if gateway_spec is None or not gateway_spec.submodule_search_locations:
        raise RuntimeError("Cannot find the installed Gateway package to verify its frozen extensions")
    require_adx = any(
        (Path(package_dir) / "extensions" / "adx" / filename).is_file()
        for package_dir in gateway_spec.submodule_search_locations
        for filename in _EXTENSION_FILES
    )
    with TemporaryDirectory(prefix="gateway-bundle-check-") as directory:
        root = Path(directory).resolve()
        (root / "config").mkdir(parents=True)
        env = os.environ.copy()
        env[_LEGACY_ADX_REQUIRED_ENV] = "1" if require_adx else "0"
        # The behavioural probe is enabled only by this process: drop any inherited
        # value first so default verification stays explicitly off.
        env.pop(_NATIVE_CONTRACT_REVIEW_ENV, None)
        if require_native_contract_review:
            env[_NATIVE_CONTRACT_REVIEW_ENV] = "1"
        env["JIUWENSWARM_DATA_DIR"] = str(root)
        env["JIUWENSWARM_HOME"] = str(root)
        env["AGENTOS_GATEWAY_LOG_DIR"] = str(root / "logs/agent")
        env.pop("JIUWENSWARM_RUNTIME_WORKSPACE_READY", None)
        result = subprocess.run(
            [str(executable), str(script)],
            cwd=root,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            check=False,
        )
        # The child has exited, including entrypoint failure handling. Its file
        # handles are closed before the parent cleans up the isolated directory.
        if result.returncode:
            logging.getLogger(__name__).error("Frozen Gateway verification failed (exit %s)", result.returncode)
            for log in sorted(root.rglob("*.log")):
                logging.getLogger(__name__).error("%s", log.read_text(encoding="utf-8", errors="replace")[-16000:])
        return result.returncode


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if getattr(sys, "frozen", False):
        verify_gateway_adapter_bundle()
        # Only the local Gateway wheel override build additionally dispatches the
        # real native routes; default verification keeps its existing scope.
        if os.environ.get(_NATIVE_CONTRACT_REVIEW_ENV) == "1":
            verify_native_contract_review_gateway()
        logging.getLogger(__name__).info("Gateway adapter frozen bundle verification passed")
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", required=True, type=Path)
    parser.add_argument(
        "--require-native-contract-review",
        action="store_true",
        help="Probe the frozen native contract-review routes inside the child.",
    )
    args = parser.parse_args()
    return run_isolated(
        args.executable,
        require_native_contract_review=args.require_native_contract_review,
    )


if __name__ == "__main__":
    raise SystemExit(main())
