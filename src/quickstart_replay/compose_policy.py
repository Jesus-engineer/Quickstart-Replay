"""Pure policy checks for rendered Docker Compose JSON configurations.

NOTE: This module enforces a denylist of dangerous Docker Compose options.
Any newly introduced dangerous Compose option is permitted until explicitly
added here.
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path

DOCKER_SOCKET_PATHS = frozenset({
    "/",
    "/var",
    "/var/run",
    "/var/run/docker.sock",
    "/run",
    "/run/docker.sock",
})

HOST_NAMESPACE_FIELDS = ("pid", "ipc", "uts", "cgroup", "userns_mode")
CONTAINER_NAMESPACE_FIELDS = ("network_mode", "pid", "ipc")

# Docker's 14 default Linux capabilities plus IPC_LOCK and SYS_NICE.
ALLOWED_CAPABILITIES = frozenset({
    "AUDIT_WRITE",
    "CHOWN",
    "DAC_OVERRIDE",
    "FOWNER",
    "FSETID",
    "IPC_LOCK",
    "KILL",
    "MKNOD",
    "NET_BIND_SERVICE",
    "NET_RAW",
    "SETFCAP",
    "SETGID",
    "SETPCAP",
    "SETUID",
    "SYS_CHROOT",
    "SYS_NICE",
})

_REMOTE_CONTEXT_RE = re.compile(r"^(?:(?:https?|git)://|github\.com/)", re.IGNORECASE)
_SSH_CONTEXT_RE = re.compile(r"^(?:ssh://|[^/\s:@]+@[^/\s:@]+:.+)", re.IGNORECASE)
_DOCKER_HUB_ALIASES = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})
_BUILTIN_NETWORK_MODES = frozenset({"host", "bridge", "none"})


class ComposePolicyError(ValueError):
    """Raised when the rendered Docker Compose config JSON has an unexpected shape."""


@dataclass(frozen=True)
class ExistingDockerResources:
    """Names of pre-existing Docker resources not belonging to the current run."""

    containers: frozenset[str] = frozenset()
    networks: frozenset[str] = frozenset()
    volumes: frozenset[str] = frozenset()
    images: frozenset[str] = frozenset()


def normalize_image_ref(ref: str) -> str:
    """Normalize an image reference to canonical registry/repository:tag form."""
    text = ref.strip()
    if not text:
        return ""

    name_tag, sep, digest = text.partition("@")
    first, slash, rest = name_tag.partition("/")
    if slash and ("." in first or ":" in first or first.lower() == "localhost"):
        registry = first.lower()
        repo_and_tag = rest
    else:
        registry = "docker.io"
        repo_and_tag = name_tag

    if registry in _DOCKER_HUB_ALIASES:
        registry = "docker.io"

    if ":" in repo_and_tag:
        repo, tag = repo_and_tag.rsplit(":", 1)
    else:
        repo = repo_and_tag
        tag = "" if sep else "latest"

    repo = repo.lower()
    if registry == "docker.io" and "/" not in repo:
        repo = f"library/{repo}"

    base = f"{registry}/{repo}"
    if tag:
        base = f"{base}:{tag}"
    if sep:
        return f"{base}@{digest}"
    return base


def evaluate_compose_policy(
    config: object,
    checkout: Path,
    existing: ExistingDockerResources | None = None,
) -> list[str]:
    """Validate rendered Compose config JSON and return all blocking reasons in stable order."""
    if not isinstance(config, dict):
        raise ComposePolicyError("compose config root must be a JSON object")
    if "services" not in config or not isinstance(config["services"], dict):
        raise ComposePolicyError("compose config must contain a 'services' object")

    resources = ExistingDockerResources() if existing is None else existing
    normalized_images = frozenset(
        norm for img in resources.images if (norm := normalize_image_ref(img))
    )
    checkout_root = checkout.resolve(strict=False)
    reasons: list[str] = []

    services = config["services"]
    for service_name in sorted(services):
        if not isinstance(service_name, str):
            raise ComposePolicyError("service names must be strings")
        service = services[service_name]
        if not isinstance(service, dict):
            raise ComposePolicyError(f"service '{service_name}' must be a JSON object")
        _check_service(
            service_name,
            service,
            checkout_root,
            resources,
            normalized_images,
            reasons,
        )

    networks = _expect_optional_dict(config.get("networks"), "networks")
    if networks is not None:
        for net_key in sorted(networks):
            if not isinstance(net_key, str):
                raise ComposePolicyError("network names must be strings")
            net_cfg = _expect_optional_dict(networks[net_key], f"networks.{net_key}")
            _check_network(net_key, net_cfg, resources, reasons)

    volumes = _expect_optional_dict(config.get("volumes"), "volumes")
    if volumes is not None:
        for vol_key in sorted(volumes):
            if not isinstance(vol_key, str):
                raise ComposePolicyError("volume names must be strings")
            vol_cfg = _expect_optional_dict(volumes[vol_key], f"volumes.{vol_key}")
            _check_volume(vol_key, vol_cfg, resources, reasons)

    secrets = _expect_optional_dict(config.get("secrets"), "secrets")
    if secrets is not None:
        for secret_key in sorted(secrets):
            if not isinstance(secret_key, str):
                raise ComposePolicyError("secret names must be strings")
            secret_cfg = _expect_optional_dict(secrets[secret_key], f"secrets.{secret_key}")
            _check_file_resource("secret", secret_key, secret_cfg, checkout_root, reasons)

    configs = _expect_optional_dict(config.get("configs"), "configs")
    if configs is not None:
        for config_key in sorted(configs):
            if not isinstance(config_key, str):
                raise ComposePolicyError("config names must be strings")
            config_cfg = _expect_optional_dict(configs[config_key], f"configs.{config_key}")
            _check_file_resource("config", config_key, config_cfg, checkout_root, reasons)

    return reasons


def _add_reason(reasons: list[str], message: str) -> None:
    if message not in reasons:
        reasons.append(message)


def _expect_optional_dict(value: object, field: str) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ComposePolicyError(f"{field} must be a JSON object")
    return value


def _expect_optional_str(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ComposePolicyError(f"{field} must be a string")
    return value


def _expect_optional_bool(value: object, field: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ComposePolicyError(f"{field} must be a boolean")
    return value


def _expect_optional_str_list(value: object, field: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ComposePolicyError(f"{field} must be a list of strings")
    return value


def _normalize_posix_path(raw: str) -> str:
    normalized = posixpath.normpath(raw.replace("\\", "/"))
    return re.sub(r"^/+", "/", normalized)


def _is_posix_absolute(raw: str) -> bool:
    return raw.startswith("/")


def _is_local_absolute_path(raw: str) -> bool:
    if not raw:
        return False
    if raw.startswith("/"):
        return True
    return Path(raw).is_absolute()


def _resolve_within_checkout(
    raw: str,
    base_dir: Path | None,
    checkout_root: Path,
) -> tuple[Path | None, bool]:
    """Resolve raw path (absolute only unless base_dir is given) and check checkout containment."""
    if os.name == "nt" and _is_posix_absolute(raw):
        return None, False
    path = Path(raw)
    if path.is_absolute():
        candidate = path
    elif base_dir is not None:
        candidate = base_dir / path
    else:
        return None, False
    resolved = candidate.resolve(strict=False)
    within = resolved == checkout_root or resolved.is_relative_to(checkout_root)
    return resolved, within


def _targets_docker_socket(raw: str, resolved: Path | None) -> bool:
    if _is_posix_absolute(raw) and _normalize_posix_path(raw) in DOCKER_SOCKET_PATHS:
        return True
    if resolved is not None:
        posix_resolved = _normalize_posix_path(resolved.as_posix())
        if posix_resolved in DOCKER_SOCKET_PATHS:
            return True
    return False


def _is_remote_build_context(value: str) -> bool:
    return bool(_REMOTE_CONTEXT_RE.match(value.strip()))


def _is_allowed_additional_context(value: str) -> bool:
    stripped = value.strip()
    lower = stripped.lower()
    if lower.startswith(("docker-image://", "service:")):
        return True
    return _is_remote_build_context(stripped)


def _dockerfile_escapes_remote_context(dockerfile: str) -> bool:
    if _is_local_absolute_path(dockerfile):
        return True
    normalized = posixpath.normpath(dockerfile.replace("\\", "/"))
    return normalized == ".." or normalized.startswith("../")


def _check_service(
    name: str,
    service: dict[str, object],
    checkout_root: Path,
    existing: ExistingDockerResources,
    normalized_images: frozenset[str],
    reasons: list[str],
) -> None:
    network_mode = _expect_optional_str(service.get("network_mode"), f"services.{name}.network_mode")
    build_raw = service.get("build")
    build_dict: dict[str, object] | None = None
    build_context_str: str | None = None
    if build_raw is not None:
        if isinstance(build_raw, str):
            build_context_str = build_raw
        elif isinstance(build_raw, dict):
            build_dict = build_raw
            build_context_str = _expect_optional_str(
                build_dict.get("context"), f"services.{name}.build.context",
            )
        else:
            raise ComposePolicyError(f"services.{name}.build must be a string or object")

    entitlements: list[str] | None = None
    if build_dict is not None:
        entitlements = _expect_optional_str_list(
            build_dict.get("entitlements"), f"services.{name}.build.entitlements",
        )

    # Rule 1: Host network.
    if network_mode is not None and network_mode.strip().lower() == "host":
        _add_reason(reasons, f"service {name}: network_mode uses host network")
    if build_dict is not None:
        build_network = _expect_optional_str(
            build_dict.get("network"), f"services.{name}.build.network",
        )
        if build_network is not None and build_network.strip().lower() == "host":
            _add_reason(reasons, f"service {name}: build.network uses host network")
    if entitlements is not None and "network.host" in entitlements:
        _add_reason(reasons, f"service {name}: build.entitlements requests network.host")

    # Rule 2: Privileged execution.
    if _expect_optional_bool(service.get("privileged"), f"services.{name}.privileged") is True:
        _add_reason(reasons, f"service {name}: privileged is enabled")
    for hook_field in ("post_start", "pre_stop"):
        hooks = service.get(hook_field)
        if hooks is not None:
            if not isinstance(hooks, list):
                raise ComposePolicyError(f"services.{name}.{hook_field} must be a list")
            for idx, hook in enumerate(hooks):
                if not isinstance(hook, dict):
                    raise ComposePolicyError(f"services.{name}.{hook_field}[{idx}] must be an object")
                if _expect_optional_bool(
                    hook.get("privileged"), f"services.{name}.{hook_field}[{idx}].privileged",
                ) is True:
                    _add_reason(reasons, f"service {name}: {hook_field} uses privileged")
    if build_dict is not None:
        if _expect_optional_bool(
            build_dict.get("privileged"), f"services.{name}.build.privileged",
        ) is True:
            _add_reason(reasons, f"service {name}: build.privileged is enabled")
    if entitlements is not None and "security.insecure" in entitlements:
        _add_reason(reasons, f"service {name}: build.entitlements requests security.insecure")

    # Rules 3 & 4: Docker socket and bind mounts outside checkout.
    volumes = service.get("volumes")
    if volumes is not None:
        if not isinstance(volumes, list):
            raise ComposePolicyError(f"services.{name}.volumes must be a list")
        for idx, mount in enumerate(volumes):
            if not isinstance(mount, dict):
                raise ComposePolicyError(f"services.{name}.volumes[{idx}] must be an object")
            mount_type = _expect_optional_str(
                mount.get("type"), f"services.{name}.volumes[{idx}].type",
            )
            if not mount_type:
                raise ComposePolicyError(f"services.{name}.volumes[{idx}].type is required")
            if mount_type == "bind":
                source = _expect_optional_str(
                    mount.get("source"), f"services.{name}.volumes[{idx}].source",
                )
                if not source:
                    raise ComposePolicyError(f"services.{name}.volumes[{idx}].source is required for bind mount")
                resolved, within = _resolve_within_checkout(source, None, checkout_root)
                if _targets_docker_socket(source, resolved):
                    _add_reason(reasons, f"service {name}: volumes mounts Docker socket")
                if not within:
                    _add_reason(reasons, f"service {name}: volumes bind mount resolves outside checkout")

    if _expect_optional_bool(service.get("use_api_socket"), f"services.{name}.use_api_socket") is True:
        _add_reason(reasons, f"service {name}: use_api_socket is enabled")

    # Rule 6: Host namespaces and container: sharing.
    for field in HOST_NAMESPACE_FIELDS:
        val = _expect_optional_str(service.get(field), f"services.{name}.{field}")
        if val is not None and val.strip().lower() == "host":
            _add_reason(reasons, f"service {name}: {field} uses host namespace")
    for field in CONTAINER_NAMESPACE_FIELDS:
        val = _expect_optional_str(service.get(field), f"services.{name}.{field}")
        if val is not None and val.strip().lower().startswith("container:"):
            _add_reason(reasons, f"service {name}: {field} shares another container namespace")
    volumes_from = _expect_optional_str_list(
        service.get("volumes_from"), f"services.{name}.volumes_from",
    )
    if volumes_from is not None:
        for entry in volumes_from:
            if entry.strip().lower().startswith("container:"):
                _add_reason(reasons, f"service {name}: volumes_from references another container")

    # Rule 7: devices, device_cgroup_rules, security_opt, cap_add.
    devices = service.get("devices")
    if devices is not None:
        if not isinstance(devices, list):
            raise ComposePolicyError(f"services.{name}.devices must be a list")
        if devices:
            _add_reason(reasons, f"service {name}: devices is not allowed")

    device_cgroup_rules = _expect_optional_str_list(
        service.get("device_cgroup_rules"), f"services.{name}.device_cgroup_rules",
    )
    if device_cgroup_rules:
        _add_reason(reasons, f"service {name}: device_cgroup_rules is not allowed")

    security_opt = _expect_optional_str_list(
        service.get("security_opt"), f"services.{name}.security_opt",
    )
    if security_opt is not None:
        for opt in security_opt:
            if _is_disallowed_security_opt(opt):
                _add_reason(reasons, f"service {name}: security_opt disables confinement")

    cap_add = _expect_optional_str_list(service.get("cap_add"), f"services.{name}.cap_add")
    if cap_add is not None:
        for cap in cap_add:
            if not _is_allowed_capability(cap):
                _add_reason(reasons, f"service {name}: cap_add requests disallowed capability")

    # Rule 8: Build paths and build.ssh.
    if build_raw is not None:
        _check_build(name, build_context_str, build_dict, checkout_root, normalized_images, reasons)

    # Rule 9: provider.
    provider = service.get("provider")
    if provider is not None:
        if not isinstance(provider, dict):
            raise ComposePolicyError(f"services.{name}.provider must be an object")
        _add_reason(reasons, f"service {name}: provider is not allowed")

    # Rule 10: Foreign container_name and network_mode.
    container_name = _expect_optional_str(
        service.get("container_name"), f"services.{name}.container_name",
    )
    if container_name is not None and container_name in existing.containers:
        _add_reason(reasons, f"service {name}: container_name collides with an existing container")

    if network_mode is not None:
        mode_lower = network_mode.strip().lower()
        if (
            mode_lower not in _BUILTIN_NETWORK_MODES
            and not mode_lower.startswith(("service:", "container:"))
            and network_mode in existing.networks
        ):
            _add_reason(reasons, f"service {name}: network_mode references an existing network")

    # Rule 11: Existing image when build is set.
    image = _expect_optional_str(service.get("image"), f"services.{name}.image")
    if build_raw is not None and image is not None:
        if normalize_image_ref(image) in normalized_images:
            _add_reason(
                reasons,
                f"service {name}: image collides with an existing image when build is set",
            )


def _check_build(
    name: str,
    context_str: str | None,
    build_dict: dict[str, object] | None,
    checkout_root: Path,
    normalized_images: frozenset[str],
    reasons: list[str],
) -> None:
    is_remote = False
    context_dir: Path | None = checkout_root

    if context_str is not None:
        if _SSH_CONTEXT_RE.match(context_str.strip()):
            is_remote = True
            context_dir = None
            _add_reason(reasons, f"service {name}: build.context uses SSH")
        elif _is_remote_build_context(context_str):
            is_remote = True
            context_dir = None
        else:
            resolved_ctx, within_ctx = _resolve_within_checkout(context_str, None, checkout_root)
            context_dir = resolved_ctx if within_ctx else None
            if not within_ctx:
                _add_reason(reasons, f"service {name}: build.context resolves outside checkout")

    if build_dict is None:
        return

    dockerfile = _expect_optional_str(
        build_dict.get("dockerfile"), f"services.{name}.build.dockerfile",
    )
    if dockerfile is not None:
        if is_remote:
            if _dockerfile_escapes_remote_context(dockerfile):
                _add_reason(reasons, f"service {name}: build.dockerfile resolves outside checkout")
        else:
            if context_dir is None:
                _add_reason(reasons, f"service {name}: build.dockerfile resolves outside checkout")
            else:
                _, within_df = _resolve_within_checkout(dockerfile, context_dir, checkout_root)
                if not within_df:
                    _add_reason(reasons, f"service {name}: build.dockerfile resolves outside checkout")

    additional_contexts = _expect_optional_dict(
        build_dict.get("additional_contexts"), f"services.{name}.build.additional_contexts",
    )
    if additional_contexts is not None:
        for ctx_key in sorted(additional_contexts):
            ctx_val = additional_contexts[ctx_key]
            if not isinstance(ctx_val, str):
                raise ComposePolicyError(
                    f"services.{name}.build.additional_contexts.{ctx_key} must be a string",
                )
            if _SSH_CONTEXT_RE.match(ctx_val.strip()):
                _add_reason(reasons, f"service {name}: build.additional_contexts uses SSH")
                continue
            if _is_allowed_additional_context(ctx_val):
                continue
            _, within_extra = _resolve_within_checkout(ctx_val, None, checkout_root)
            if not within_extra:
                _add_reason(
                    reasons,
                    f"service {name}: build.additional_contexts resolves outside checkout",
                )

    ssh = build_dict.get("ssh")
    if ssh is not None:
        if not isinstance(ssh, (list, dict, str)):
            raise ComposePolicyError(f"services.{name}.build.ssh must be a list, object, or string")
        if ssh:
            _add_reason(reasons, f"service {name}: build.ssh is not allowed")

    tags = _expect_optional_str_list(build_dict.get("tags"), f"services.{name}.build.tags")
    if tags is not None:
        for tag in tags:
            if normalize_image_ref(tag) in normalized_images:
                _add_reason(reasons, f"service {name}: build.tags collides with an existing image")


def _is_disallowed_security_opt(opt: str) -> bool:
    lower = opt.strip().lower()
    if lower == "unconfined":
        return True
    match = re.split(r"[:=]", lower, maxsplit=1)
    if len(match) != 2:
        return False
    key, value = match[0].strip(), match[1].strip()
    if value == "unconfined":
        return True
    if key == "label" and value == "disable":
        return True
    return False


def _is_allowed_capability(cap: str) -> bool:
    norm = cap.strip().upper()
    if norm.startswith("CAP_"):
        norm = norm[4:]
    return norm in ALLOWED_CAPABILITIES


def _effective_resource_name(key: str, cfg: dict[str, object] | None, kind: str) -> str:
    if cfg is None:
        return key
    explicit_name = _expect_optional_str(cfg.get("name"), f"{kind}.{key}.name")
    if explicit_name is not None:
        return explicit_name
    external = cfg.get("external")
    if external is not None:
        if isinstance(external, dict):
            ext_name = _expect_optional_str(external.get("name"), f"{kind}.{key}.external.name")
            if ext_name is not None:
                return ext_name
        elif not isinstance(external, bool):
            raise ComposePolicyError(f"{kind}.{key}.external must be a boolean or object")
    return key


def _check_network(
    key: str,
    cfg: dict[str, object] | None,
    existing: ExistingDockerResources,
    reasons: list[str],
) -> None:
    effective_name = _effective_resource_name(key, cfg, "networks")
    if effective_name in existing.networks:
        _add_reason(reasons, f"network {key}: name collides with an existing network")


def _check_volume(
    key: str,
    cfg: dict[str, object] | None,
    existing: ExistingDockerResources,
    reasons: list[str],
) -> None:
    if cfg is not None:
        driver_opts = _expect_optional_dict(cfg.get("driver_opts"), f"volumes.{key}.driver_opts")
        if driver_opts is not None:
            device = _expect_optional_str(
                driver_opts.get("device"), f"volumes.{key}.driver_opts.device",
            )
            if device is not None:
                if _is_posix_absolute(device) and _normalize_posix_path(device) in DOCKER_SOCKET_PATHS:
                    _add_reason(reasons, f"volume {key}: driver_opts.device targets Docker socket")
                if _is_local_absolute_path(device):
                    _add_reason(
                        reasons,
                        f"volume {key}: driver_opts.device uses an absolute local path",
                    )

    effective_name = _effective_resource_name(key, cfg, "volumes")
    if effective_name in existing.volumes:
        _add_reason(reasons, f"volume {key}: name collides with an existing volume")


def _check_file_resource(
    kind: str,
    key: str,
    cfg: dict[str, object] | None,
    checkout_root: Path,
    reasons: list[str],
) -> None:
    if cfg is None or "file" not in cfg or cfg["file"] is None:
        return
    file_path = _expect_optional_str(cfg.get("file"), f"{kind}s.{key}.file")
    if not file_path:
        raise ComposePolicyError(f"{kind}s.{key}.file must be a non-empty string")
    _, within = _resolve_within_checkout(file_path, None, checkout_root)
    if not within:
        _add_reason(reasons, f"{kind} {key}: file resolves outside checkout")
