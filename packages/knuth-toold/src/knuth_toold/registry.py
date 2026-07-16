from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from importlib.metadata import entry_points
from uuid import uuid4

from knuth_toold.base import ToolManifest
from knuth_toold.providers import ToolProvider


def tool_provider_identity(provider: ToolProvider) -> str:
    """Canonical identity used by binding digests and trusted host rules."""
    return (
        f"{provider.__class__.__module__}."
        f"{provider.__class__.__qualname__}:{provider.name}"
    )


@dataclass(frozen=True)
class ToolBinding:
    """One model-visible spec bound to one exact provider revision."""

    manifest: ToolManifest
    provider: ToolProvider
    provider_identity: str
    provider_revision: str
    digest: str


@dataclass(frozen=True)
class ToolCatalogSnapshot:
    """Immutable catalog used by one model request."""

    bindings: tuple[ToolBinding, ...]

    def get(self, name: str) -> ToolBinding:
        for binding in self.bindings:
            if binding.manifest.name == name:
                return binding
        raise KeyError(name)

    def specs(self) -> list[dict]:
        return [binding.manifest.to_func_spec() for binding in self.bindings]

    def digests(self) -> dict[str, str]:
        return {
            binding.manifest.name: binding.digest for binding in self.bindings
        }


class ToolRegistry:
    def __init__(
        self,
        *,
        enable_entry_point_discovery: bool = False,
    ) -> None:
        self._providers: dict[str, ToolProvider] = {}
        self._manifest_index: dict[str, tuple[ToolManifest, str]] = {}
        self._provider_nonces: dict[str, str] = {}
        self._retained_bindings: dict[tuple[str, str], ToolBinding] = {}
        # Entry-point plugins execute third-party code in-process; they stay
        # off unless the host explicitly opted in (--enable-plugins).
        self._enable_entry_point_discovery = enable_entry_point_discovery
        self._entry_points_discovered = False

    def add_provider(self, provider: ToolProvider) -> None:
        if provider.name in self._providers:
            raise ValueError(f"Tool provider already registered: {provider.name}")
        self._providers[provider.name] = provider
        self._provider_nonces[provider.name] = uuid4().hex
        self._manifest_index.clear()

    async def snapshot(self, run_id: str) -> ToolCatalogSnapshot:
        if self._enable_entry_point_discovery and not self._entry_points_discovered:
            self._discover_entry_points()
        manifest_index: dict[str, tuple[ToolManifest, str]] = {}
        bindings: list[ToolBinding] = []
        for provider_name, provider in self._providers.items():
            scoped_list = getattr(provider, "list_tools_for_run", None)
            manifests = (
                await scoped_list(run_id)
                if scoped_list is not None
                else await provider.list_tools()
            )
            for manifest in manifests:
                if manifest.name in manifest_index:
                    _, existing_provider = manifest_index[manifest.name]
                    raise ValueError(
                        "Tool name conflict: "
                        f"{manifest.name} from provider {provider_name} "
                        f"conflicts with provider {existing_provider}"
                    )
                frozen_manifest = manifest.model_copy(
                    update={"provider": provider_name}
                )
                manifest_index[manifest.name] = (
                    frozen_manifest,
                    provider_name,
                )
                identity = tool_provider_identity(provider)
                revision_fn = getattr(provider, "binding_revision", None)
                revision = (
                    revision_fn(run_id, frozen_manifest.name)
                    if revision_fn is not None
                    else f"volatile:{self._provider_nonces[provider_name]}"
                )
                if not isinstance(revision, str) or not revision:
                    raise ValueError(
                        f"Tool provider {provider_name} returned an invalid binding revision"
                    )
                binding = ToolBinding(
                    manifest=frozen_manifest,
                    provider=provider,
                    provider_identity=identity,
                    provider_revision=revision,
                    digest=_binding_digest(
                        frozen_manifest,
                        provider_identity=identity,
                        provider_revision=revision,
                    ),
                )
                bindings.append(binding)
                if getattr(provider, "retains_historical_bindings", False):
                    self._retained_bindings[(run_id, binding.digest)] = binding
        # Legacy registry getters expose only the last completed snapshot.
        # Broker/runtime paths consume the returned value and never depend on
        # this shared compatibility index, so concurrent run snapshots cannot
        # contaminate one another while they are being assembled.
        self._manifest_index = manifest_index
        return ToolCatalogSnapshot(bindings=tuple(bindings))

    async def refresh(self, run_id: str = "registry") -> None:
        await self.snapshot(run_id)

    def get_manifest(self, name: str) -> ToolManifest:
        return self._manifest_index[name][0]

    def get_provider_for_tool(self, name: str) -> ToolProvider:
        return self._providers[self._manifest_index[name][1]]

    def list_visible_manifests(self) -> list[ToolManifest]:
        return [item[0] for item in self._manifest_index.values()]

    def retained_binding(
        self, run_id: str, tool_name: str, digest: str
    ) -> ToolBinding | None:
        binding = self._retained_bindings.get((run_id, digest))
        if binding is None or binding.manifest.name != tool_name:
            return None
        return binding

    def release_run(self, run_id: str) -> None:
        self._retained_bindings = {
            key: binding
            for key, binding in self._retained_bindings.items()
            if key[0] != run_id
        }
        for provider in self._providers.values():
            release = getattr(provider, "release_run", None)
            if release is not None:
                release(run_id)

    def _discover_entry_points(self, group: str = "knuth.tools") -> None:
        for entry_point in entry_points(group=group):
            factory = entry_point.load()
            self.add_provider(factory())
        self._entry_points_discovered = True


def _binding_digest(
    manifest: ToolManifest,
    *,
    provider_identity: str,
    provider_revision: str,
) -> str:
    payload = {
        "manifest": manifest.model_dump(mode="json", exclude={"provider"}),
        "provider_identity": provider_identity,
        "provider_revision": provider_revision,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
